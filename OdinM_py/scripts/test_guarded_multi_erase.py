"""Synthetic guarded erase tests; no hardware access or erase commands."""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from erase_report import EraseReportError, EraseReportStore  # noqa: E402
from confirmed_disk import isolate_disk  # noqa: E402
from erase_worker import (  # noqa: E402
    EraseError,
    attest_destroy,
    prepare_destroy,
    revalidate_erase_target,
    run_clear,
)
from guarded_flash_safety import (  # noqa: E402
    DiskIdentity,
    ProtectedHardwareStore,
    ProtectedRecord,
)


def disk(number=3, **updates):
    baseline = DiskIdentity(
        disk_number=number, unique_id=f"test-device-{number}", serial=f"SERIAL-{number}",
        model="Synthetic Disk", manufacturer="Test", size_bytes=4096,
        bus_type=7, bus_name="USB", device_path=f"test-path-{number}",
        location=f"test-port-{number}", removable=True,
    )
    return replace(baseline, **updates)


def stores(folder):
    protected = ProtectedHardwareStore(Path(folder) / "protected.json")
    protected.save([ProtectedRecord.from_disk(
        disk(0, system_reasons=("Windows system disk",)),
        "2026-12-15T00:00:00+00:00",
    )])
    reports = EraseReportStore(
        Path(folder) / "reports", disk_number_provider=lambda _path: 0,
        system_disk_provider=lambda: 0,
    )
    return protected, reports


class FakeDisk:
    def __init__(self, data, write=False):
        self.data = data
        self.writable = write
        self.offset = 0

    @property
    def size(self):
        return len(self.data)

    @property
    def sector_size(self):
        return 512

    def seek(self, offset):
        self.offset = offset

    def write(self, block):
        assert self.writable
        self.data[self.offset:self.offset + len(block)] = block
        self.offset += len(block)
        return len(block)

    def read(self, count):
        block = bytes(self.data[self.offset:self.offset + count])
        self.offset += len(block)
        return block

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


class FakeLease:
    def validate(self, _disk):
        return None

    def close(self):
        return None


def clear_with_fakes(expected, protected, reports, *, inventory=None, cancel=None, data=None):
    data = data if data is not None else bytearray(b"X" * 4096)
    events = []

    def factory(_path, write=False):
        events.append("write_open" if write else "read_open")
        return FakeDisk(data, write=write)

    def isolate(_disk, _image, **_kwargs):
        assert _kwargs["allow_fixed"] is True
        events.append("isolate")
        return FakeLease()

    outcome = run_clear(
        expected, protected, reports, confirmed_disk_number=expected.disk_number,
        operator="Operator One", should_cancel=cancel or (lambda: False),
        inventory_provider=inventory or (lambda: [disk(0), expected]),
        isolate_provider=isolate, disk_factory=factory,
        flush_provider=lambda _disk: events.append("flush"),
        bridge_probe=lambda: False,
    )
    return outcome, data, events


@pytest.mark.parametrize("removable", [True, False])
def test_clear_writes_and_reads_back_entire_addressable_disk(removable):
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=removable)
        result, data, events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), target],
        )
        assert result.status == "completed_clear"
        assert result.bytes_written == result.bytes_verified == len(data)
        assert data == bytes(len(data))
        assert events == ["isolate", "write_open", "flush", "read_open"]
        report = json.loads(result.report_path.read_text(encoding="utf-8"))
        assert report["status"] == "completed_clear"
        assert report["level"] == "Clear"


@pytest.mark.parametrize("inventory", [
    lambda target: [disk(0), replace(target, system_reasons=("Windows boot disk",))],
    lambda target: [disk(0), replace(target, classification_complete=False)],
    lambda target: [disk(0), replace(target, unique_id="", serial="")],
    lambda target: [disk(0), replace(target, location="changed")],
    lambda target: [disk(0)],
    lambda target: [disk(0), target, replace(target, disk_number=4)],
])
def test_denied_target_never_opens_or_isolates(inventory):
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        calls = []
        with pytest.raises(EraseError):
            run_clear(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", should_cancel=lambda: False,
                inventory_provider=lambda: inventory(disk()),
                isolate_provider=lambda *_args, **_kwargs: calls.append("isolate"),
                disk_factory=lambda *_args, **_kwargs: calls.append("open"),
                bridge_probe=lambda: False,
            )
        assert calls == []


def test_missing_baseline_fails_closed():
    with tempfile.TemporaryDirectory() as folder:
        protected = ProtectedHardwareStore(Path(folder) / "missing.json")
        reports = EraseReportStore(
            Path(folder) / "reports", disk_number_provider=lambda _path: 0,
            system_disk_provider=lambda: 0,
        )
        with pytest.raises(EraseError, match="baseline"):
            revalidate_erase_target(disk(), protected, inventory_provider=lambda: [disk()])
        assert not reports.root.exists()


def test_report_on_target_fails_before_isolation_or_write():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reports.disk_number_provider = lambda _path: 3
        reports.system_disk_provider = lambda: 3
        calls = []
        with pytest.raises(EraseReportError, match="selected target"):
            run_clear(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", should_cancel=lambda: False,
                inventory_provider=lambda: [disk(0), disk()],
                isolate_provider=lambda *_args, **_kwargs: calls.append("isolate"),
                disk_factory=lambda *_args, **_kwargs: calls.append("open"),
                bridge_probe=lambda: False,
            )
        assert calls == []


def test_shared_isolation_accepts_guarded_disk_identity_serial():
    target = disk(removable=False)
    seen = []

    def provider(number, _image, _store, **details):
        seen.append((number, details["expected_serial"]))
        return target

    lease = isolate_disk(
        target, "", allow_fixed=True, target_provider=provider,
        paths=object(), bridge_probe=lambda: False,
    )
    try:
        assert seen == [(target.disk_number, target.serial)] * 3
        lease.validate(target)
    finally:
        lease.close()


def test_target_change_after_isolation_never_opens_raw_disk():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        calls = []
        inventory_calls = 0

        def inventory():
            nonlocal inventory_calls
            inventory_calls += 1
            target = disk() if inventory_calls < 2 else disk(location="changed")
            return [disk(0), target]

        with pytest.raises(EraseError, match="classification changed"):
            run_clear(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", should_cancel=lambda: False,
                inventory_provider=inventory,
                isolate_provider=lambda *_args, **_kwargs: (calls.append("isolate"), FakeLease())[1],
                disk_factory=lambda *_args, **_kwargs: calls.append("open"),
                bridge_probe=lambda: False,
            )
        assert calls == ["isolate"]
        report_files = list(reports.root.glob("*.json"))
        assert len(report_files) == 1
        assert json.loads(report_files[0].read_text(encoding="utf-8"))["status"] == "failed_before_change"


def test_cancel_after_write_is_never_reported_as_complete():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        checks = iter([False, False, True, True])
        result, _data, _events = clear_with_fakes(
            disk(), protected, reports, cancel=lambda: next(checks, True),
        )
        assert result.status == "partial_or_unverified"
        assert result.bytes_written > 0
        assert result.bytes_verified == 0


def test_destroy_requires_separate_operator_attestation():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        result = prepare_destroy(
            disk(), protected, reports, confirmed_disk_number=3,
            operator="Operator One", inventory_provider=lambda: [disk(0), disk()],
        )
        assert result.status == "pending_physical_destruction"
        with pytest.raises(EraseError, match="evidence"):
            attest_destroy(disk(), reports, result.report_path,
                           operator="Operator One", evidence="")
        completed = attest_destroy(
            disk(), reports, result.report_path, operator="Operator One",
            evidence="disposal-reference-123",
        )
        assert completed.status == "operator_attested_destroyed"
        with pytest.raises(EraseError, match="pending"):
            attest_destroy(disk(), reports, result.report_path,
                           operator="Operator One", evidence="again")
