"""CrystalDiskInfo paste parsing stays within the cleared drive section."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crystaldiskinfo_report import (  # noqa: E402
    CrystalDiskInfoParseError,
    parse_crystaldiskinfo_report,
)


def section(number: int, model: str, serial: str, firmware: str,
            health: str, smart05: str) -> str:
    return (
        f"{'-' * 60}\n({number:02d}) {model}\n{'-' * 60}\n"
        f"Model : {model}\nFirmware : {firmware}\nSerial Number : {serial}\n"
        f"Health Status : {health}\nDrive Letter : \n\n"
        f"-- S.M.A.R.T. {'-' * 40}\n{smart05}\n"
    )


def report(*, model: str = "CFast 3ME4", serial: str = "CARD-ONE",
           firmware: str = "L19325G", target_05: str =
           "05 100 100 __1 000000000000 Reallocated Sectors Count") -> str:
    return (
        "CrystalDiskInfo 9.9.2 x64\n"
        + section(1, "Windows NVMe", "SYSTEM-1", "FW-1", "Good",
                  "05 100 100 __0 00000000000C Percentage Used")
        + section(2, "Windows SATA", "SYSTEM-2", "FW-2", "Caution",
                  "05 100 100 __1 000000000099 Reallocated Sector Count")
        + section(3, model, serial, firmware, "Good (100%)", target_05)
    )


def parse(text: str):
    return parse_crystaldiskinfo_report(
        text, expected_model="CFast 3ME4", expected_serial="CARD-ONE",
        expected_firmware="L19325G",
    )


def test_selects_only_serial_matched_section():
    result = parse(report())
    assert result.observed_identity == "CFast 3ME4 serial CARD-ONE firmware L19325G"
    assert result.health_status == "Good"
    assert result.smart_05_raw_hex == "000000000000"
    assert result.target_header_lines[0] == "-" * 60
    assert "Serial Number : CARD-ONE" in result.target_header_lines
    assert "Health Status : Good (100%)" in result.target_header_lines
    assert all("SYSTEM-1" not in line and "SYSTEM-2" not in line
               for line in result.target_header_lines)
    assert all("S.M.A.R.T." not in line and not line.startswith("05 ")
               for line in result.target_header_lines)


@pytest.mark.parametrize("change", [
    {"model": "Other card"}, {"serial": "OTHER-CARD"}, {"firmware": "OTHER-FW"},
])
def test_rejects_wrong_identity(change):
    with pytest.raises(CrystalDiskInfoParseError):
        parse(report(**change))


def test_rejects_duplicate_serial_sections():
    duplicate = section(4, "CFast 3ME4", "CARD-ONE", "L19325G", "Bad", "")
    with pytest.raises(CrystalDiskInfoParseError, match="multiple drive sections"):
        parse(report() + duplicate)


def test_missing_smart_05_stays_blank():
    result = parse(report(target_05="09 100 100 __1 000000000000 Power On Hours"))
    assert result.smart_05_raw_hex == ""


def test_rejects_non_report_and_oversized_text():
    for text in ("not a report", "CrystalDiskInfo\n" + "x" * 1_000_000):
        with pytest.raises(CrystalDiskInfoParseError):
            parse(text)
