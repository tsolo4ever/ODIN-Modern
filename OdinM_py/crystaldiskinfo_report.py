"""Parse one matching drive from CrystalDiskInfo's Edit > Copy text report."""

from __future__ import annotations

import re
from dataclasses import dataclass


_SECTION = re.compile(
    r"(?m)^-{8,}[ \t]*\r?\n[ \t]*\(\d+\)[ \t]+[^\r\n]+\r?\n-{8,}[ \t]*$",
)
_REALLOCATED_05 = re.compile(
    r"^[ \t]*05[ \t]+(?:\S+[ \t]+){3}([0-9A-Fa-f]{12,16})[ \t]+"
    r"Reallocated Sectors? Count[ \t]*$",
    re.IGNORECASE,
)
_HEALTH = re.compile(r"^(Good|Caution|Bad|Unknown)\b", re.IGNORECASE)
MAX_REPORT_CHARS = 1_000_000


class CrystalDiskInfoParseError(ValueError):
    pass


@dataclass(frozen=True)
class CrystalDiskInfoHealth:
    model: str
    serial: str
    firmware: str
    health_status: str
    smart_05_raw_hex: str
    target_header_lines: tuple[str, ...]

    @property
    def observed_identity(self) -> str:
        identity = f"{self.model} serial {self.serial}"
        return f"{identity} firmware {self.firmware}" if self.firmware else identity


def _field(section: str, label: str) -> str:
    match = re.search(
        rf"(?m)^[ \t]*{re.escape(label)}[ \t]*:[ \t]*([^\r\n]*)",
        section,
    )
    return match.group(1).strip() if match else ""


def parse_crystaldiskinfo_report(
    text: str, *, expected_model: str, expected_serial: str,
    expected_firmware: str = "",
) -> CrystalDiskInfoHealth:
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_REPORT_CHARS:
        raise CrystalDiskInfoParseError("CrystalDiskInfo text is empty or too large")
    if "CrystalDiskInfo" not in text[:500]:
        raise CrystalDiskInfoParseError("paste the full CrystalDiskInfo Edit > Copy report")
    if not expected_model.strip() or not expected_serial.strip():
        raise CrystalDiskInfoParseError("Clear target model and serial are required")

    headers = list(_SECTION.finditer(text))
    matching_sections = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        section = text[header.end():end]
        if _field(section, "Serial Number").casefold() == expected_serial.strip().casefold():
            matching_sections.append((section, text[header.start():end]))
    if len(matching_sections) != 1:
        raise CrystalDiskInfoParseError(
            "expected card serial is missing or appears in multiple drive sections"
        )

    section, header_block = matching_sections[0]
    model = _field(section, "Model")
    serial = _field(section, "Serial Number")
    firmware = _field(section, "Firmware")
    if model.casefold() != expected_model.strip().casefold():
        raise CrystalDiskInfoParseError("CrystalDiskInfo model differs from the Clear target")
    if expected_firmware.strip() and firmware.casefold() != expected_firmware.strip().casefold():
        raise CrystalDiskInfoParseError("CrystalDiskInfo firmware differs from the Clear target")

    health = _HEALTH.match(_field(section, "Health Status"))
    if health is None:
        raise CrystalDiskInfoParseError("target health status is missing or unsupported")
    health_status = health.group(1).capitalize()
    raw_values = [
        match.group(1).upper()
        for line in section.splitlines()
        if (match := _REALLOCATED_05.match(line)) is not None
    ]
    if len(raw_values) > 1:
        raise CrystalDiskInfoParseError("target has ambiguous SMART 05 values")
    subsection = re.search(r"(?m)^-- [^\r\n]+", header_block)
    if subsection is not None:
        header_block = header_block[:subsection.start()]
    header_lines = tuple(line.rstrip("\r") for line in header_block.splitlines())
    while header_lines and not header_lines[-1].strip():
        header_lines = header_lines[:-1]
    return CrystalDiskInfoHealth(
        model=model, serial=serial, firmware=firmware,
        health_status=health_status,
        smart_05_raw_hex=raw_values[0] if raw_values else "",
        target_header_lines=header_lines,
    )
