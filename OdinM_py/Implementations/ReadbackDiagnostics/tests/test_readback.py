"""Synthetic read-only comparison tests; no physical disk is opened."""

import contextlib
import hashlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "readback_diagnostic.py"
SPEC = importlib.util.spec_from_file_location("readback_diagnostic", MODULE)
diagnostic = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diagnostic)


class ReadbackTests(unittest.TestCase):
    def test_matching_multiple_chunks_keeps_inputs_and_complete_hash(self):
        data = bytes(range(256)) * 12
        source, target = io.BytesIO(data), io.BytesIO(data)
        progress = []
        with patch.object(diagnostic, "CHUNK_BYTES", 1024):
            result = diagnostic.compare_readers(
                source, target, len(data), lambda a, b: progress.append((a, b))
            )
        self.assertTrue(result["match"])
        self.assertEqual(result["image_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(result["target_sha256"], result["image_sha256"])
        self.assertIsNone(result["first_difference_offset"])
        self.assertEqual(progress[-1], (len(data), len(data)))
        self.assertEqual(source.getvalue(), data)
        self.assertEqual(target.getvalue(), data)

    def test_signature_difference_reports_exact_offset(self):
        data = bytes(2048)
        target = bytearray(data)
        target[440] = 7
        result = diagnostic.compare_readers(io.BytesIO(data), io.BytesIO(target), len(data))
        self.assertFalse(result["match"])
        self.assertEqual(result["first_difference_offset"], 440)
        self.assertFalse(result["mbr_signature_equal"])
        self.assertFalse(result["first_sector_equal"])

    def test_difference_after_chunk_boundary_preserves_sector_distinction(self):
        data = bytes(2500)
        target = bytearray(data)
        target[1031] = 1
        target[2200] = 2
        with patch.object(diagnostic, "CHUNK_BYTES", 1024):
            result = diagnostic.compare_readers(io.BytesIO(data), io.BytesIO(target), len(data))
        self.assertEqual(result["first_difference_offset"], 1031)
        self.assertEqual(result["differing_chunks"], 2)
        self.assertTrue(result["first_sector_equal"])
        self.assertTrue(result["mbr_signature_equal"])

    def test_short_target_is_an_error(self):
        with self.assertRaisesRegex(OSError, "disk returned 511"):
            diagnostic.compare_readers(io.BytesIO(bytes(512)), io.BytesIO(bytes(511)), 512)

    def test_short_image_is_an_error(self):
        with self.assertRaisesRegex(OSError, "image returned 511"):
            diagnostic.compare_readers(io.BytesIO(bytes(511)), io.BytesIO(bytes(512)), 512)

    def test_empty_range_is_not_success(self):
        with self.assertRaises(ValueError):
            diagnostic.compare_readers(io.BytesIO(), io.BytesIO(), 0)

    def test_identity_preflight_rejects_reused_or_protected_target(self):
        valid = {
            "Number": 2,
            "SerialNumber": "card",
            "IsBoot": False,
            "IsSystem": False,
            "BusType": 7,
            "Size": 4096,
        }
        diagnostic.validate_identity(valid, 2, "card", 4096)
        for change in (
            {"Number": 3},
            {"SerialNumber": "other"},
            {"IsBoot": True},
            {"IsSystem": True},
            {"BusType": 17},
            {"Size": 2048},
        ):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                diagnostic.validate_identity(valid | change, 2, "card", 4096)

    def test_existing_report_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "existing.json"
            report.write_text("preserve", encoding="utf-8")
            argv = [
                str(MODULE),
                "--disk",
                "2",
                "--serial",
                "card",
                "--image",
                "example.img",
                "--report",
                str(report),
            ]
            with patch.object(sys, "argv", argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    diagnostic.main()
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(report.read_text(encoding="utf-8"), "preserve")


if __name__ == "__main__":
    unittest.main()
