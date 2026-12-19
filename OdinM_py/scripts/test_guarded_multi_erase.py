"""Synthetic guarded erase tests; no hardware access or erase commands."""

from __future__ import annotations

import ctypes
import json
import struct
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import erase_worker as erase_module  # noqa: E402
import erase_report as report_module  # noqa: E402
from erase_report import EraseReportError, EraseReportStore  # noqa: E402
from confirmed_disk import isolate_disk  # noqa: E402
from erase_worker import (  # noqa: E402
    EraseError,
    EraseMediaIdentity,
    attest_destroy,
    identify_cfast_media,
    prepare_destroy,
    prepare_failed_clear_destroy,
    prepare_unattached_destroy,
    record_associated_smart_card_outcome,
    record_clear_health_review,
    revalidate_erase_target,
    run_clear,
)
from guarded_flash_safety import (  # noqa: E402
    DiskIdentity,
    ProtectedHardwareStore,
    ProtectedRecord,
)

ATTEST_EXTRA = {
    "media_identity": "Test Synthetic Disk SERIAL-3",
    "procedure_text": "Operator-entered procedure for test media",
}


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
    def __init__(self, data, write=False, transfer_limit=524288):
        self.data = data
        self.writable = write
        self.offset = 0
        self.transfer_limit = transfer_limit

    @property
    def size(self):
        return len(self.data)

    @property
    def sector_size(self):
        return 512

    @property
    def adapter_max_transfer_bytes(self):
        if self.transfer_limit is None:
            raise OSError("synthetic adapter query failed")
        return self.transfer_limit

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


class FakePreparation:
    def __init__(self, _disk, _revalidate, report):
        self.prepared = False
        self.required = False
        self.record = report.setdefault("disk_preparation", {})

    def prepare(self):
        self.prepared = True
        self.record["preparation"] = "verified_offline"

    def verify(self):
        return None

    def restore(self):
        self.record["restoration"] = "verified_original_state"


def clear_with_fakes(expected, protected, reports, *, inventory=None, cancel=None, data=None,
                     media=None, media_probe=None, fake_disk_type=FakeDisk,
                     retry_wait=lambda _seconds: None, preparation_factory=FakePreparation,
                     lease_factory=FakeLease):
    data = data if data is not None else bytearray(b"X" * 4096)
    events = []

    def factory(_path, write=False):
        events.append("write_open" if write else "read_open")
        return fake_disk_type(data, write=write)

    def isolate(_disk, _image, **_kwargs):
        assert _kwargs["allow_fixed"] is True
        events.append("isolate")
        return lease_factory()

    outcome = run_clear(
        expected, protected, reports, confirmed_disk_number=expected.disk_number,
        operator="Operator One", media_label="Synthetic software v1",
        associated_smart_card_identity="SMART-CARD-1",
        should_cancel=cancel or (lambda: False),
        inventory_provider=inventory or (lambda: [disk(0), expected]),
        isolate_provider=isolate, disk_factory=factory,
        flush_provider=lambda _disk: events.append("flush"),
        bridge_probe=lambda: False,
        expected_media_identity=media,
        retry_wait=retry_wait,
        preparation_factory=preparation_factory,
        **({"media_probe": media_probe} if media_probe is not None else {}),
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
        assert report["media_label"]["text"] == "Synthetic software v1"
        assert report["associated_smart_card"]["identity"] == "SMART-CARD-1"
        assert report["associated_smart_card"]["destruction_status"] == "not_attested"


class OfflineWorld:
    def __init__(self, target, *, offline=False):
        self.target = target
        self.row = {
            "number": target.disk_number, "size": target.size_bytes,
            "unique": target.unique_id, "bus": target.bus_type,
            "pnp": "SYNTHETIC-PNP-3", "offline": offline,
            "system": False, "boot": False,
        }
        self.events = []
        self.no_change = False
        self.fail_offline = False
        self.fail_restore = False
        self.swap_after_offline = False

    def inventory(self):
        self.events.append("state_query")
        return [self.row.copy()]

    def transition(self, _identity, offline):
        self.events.append("offline" if offline else "online")
        if offline and self.fail_offline:
            raise OSError("synthetic offline failure")
        if not offline and self.fail_restore:
            raise OSError("synthetic online failure")
        if not self.no_change:
            self.row["offline"] = offline
        if offline and self.swap_after_offline:
            self.target = replace(self.target, location="other-port")

    def factory(self, target, revalidate, report):
        return erase_module.ClearDiskPreparation(
            target, revalidate, report, inventory=self.inventory,
            transition=self.transition,
        )


def test_fixed_usb_clear_offlines_verifies_and_restores():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)
        result, data, events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), world.target],
            preparation_factory=world.factory,
        )
        assert result.status == "completed_clear"
        assert data == bytes(len(data))
        assert events[0] == "isolate"
        assert world.events.index("offline") < world.events.index("online")
        assert world.row["offline"] is False
        record = reports.load(result.report_path)["disk_preparation"]
        assert record == {
            "offline_required": True, "original_offline": False,
            "preparation": "verified_offline", "restoration": "verified_original_state",
        }


def test_cfast_reader_requires_offline_even_if_removable_signal_is_true():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast card", "CARD-ONE", "1.0", 4096)
        world = OfflineWorld(target)
        result, _data, _events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), world.target],
            media=media, media_probe=lambda _disk: media,
            preparation_factory=world.factory,
        )
        assert result.status == "completed_clear"
        assert "offline" in world.events and "online" in world.events


def test_removable_media_does_not_request_unsupported_offline_transition():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=True)
        world = OfflineWorld(target)
        world.inventory = lambda: (_ for _ in ()).throw(OSError("offline unsupported"))
        result, _data, _events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), target],
            preparation_factory=world.factory,
        )
        assert result.status == "completed_clear"
        assert reports.load(result.report_path)["disk_preparation"]["preparation"] == (
            "offline_not_required_for_removable_media"
        )


@pytest.mark.parametrize("failure", ["command", "no_change", "identity"])
def test_offline_preparation_failure_blocks_raw_write_and_is_reported(failure):
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)
        world.fail_offline = failure == "command"
        world.no_change = failure == "no_change"
        world.swap_after_offline = failure == "identity"
        data = bytearray(b"X" * 4096)
        with pytest.raises(EraseError):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), world.target],
                data=data, preparation_factory=world.factory,
            )
        assert data == b"X" * 4096
        record = reports.list_reports()[0][1]
        assert record["status"] == (
            "partial_or_unknown" if failure == "identity" else "failed_before_change"
        )
        assert record["disk_preparation"]["preparation"] == "offline_attempted"
        if failure == "identity":
            assert "online" not in world.events
            assert record["disk_preparation"]["restoration"] == "failed_or_indeterminate"
        else:
            assert record["disk_preparation"]["restoration"] == "verified_original_state"


def test_originally_offline_disk_remains_offline_after_clear():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target, offline=True)
        result, _data, _events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), target],
            preparation_factory=world.factory,
        )
        assert result.status == "completed_clear"
        assert world.row["offline"] is True
        assert "offline" not in world.events and "online" not in world.events
        assert reports.load(result.report_path)["disk_preparation"]["original_offline"] is True


def test_cancel_after_offline_restores_before_reporting_cancelled():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)
        checks = iter([False, True, True])
        result, data, events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), target],
            cancel=lambda: next(checks, True), preparation_factory=world.factory,
        )
        assert result.status == "cancelled_before_change"
        assert data == b"X" * 4096
        assert "write_open" not in events
        assert world.row["offline"] is False
        assert reports.load(result.report_path)["disk_preparation"]["restoration"] == "verified_original_state"


def test_cancel_after_write_restores_disk_without_completed_clear():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)
        checks = iter([False, False, False, True])
        result, _data, _events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), target],
            cancel=lambda: next(checks, True), preparation_factory=world.factory,
        )
        assert result.status == "partial_or_unverified"
        assert result.bytes_written > 0
        assert world.row["offline"] is False
        assert reports.load(result.report_path)["disk_preparation"]["restoration"] == (
            "verified_original_state"
        )


def test_failed_write_restores_disk_and_failed_restore_never_reports_completed():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)

        class FailedWrite(FakeDisk):
            def write(self, _block):
                raise OSError("synthetic write failed")

        with pytest.raises(EraseError, match="write failed"):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), target],
                fake_disk_type=FailedWrite, preparation_factory=world.factory,
            )
        assert world.row["offline"] is False
        assert reports.list_reports()[0][1]["disk_preparation"]["restoration"] == (
            "verified_original_state"
        )

        world.fail_restore = True
        with pytest.raises(EraseError, match="restoration failed"):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), target],
                preparation_factory=world.factory,
            )
        assert world.row["offline"] is True
        assert any(record["status"] == "partial_or_unknown"
                   and record["disk_preparation"]["restoration"] == "failed_or_indeterminate"
                   for _path, record in reports.list_reports())


def test_volume_isolation_cleanup_failure_still_restores_offline_state():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)

        class BadLease(FakeLease):
            def close(self):
                raise OSError("synthetic lock release failure")

        with pytest.raises(EraseError, match="isolation cleanup failed"):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), target],
                preparation_factory=world.factory, lease_factory=BadLease,
            )
        assert world.row["offline"] is False
        report = reports.list_reports()[0][1]
        assert report["status"] == "partial_or_unknown"
        assert report["disk_preparation"]["restoration"] == "verified_original_state"


def test_protected_disk_never_reaches_offline_preparation():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False, system_reasons=("Windows system disk",))
        world = OfflineWorld(target)
        with pytest.raises(EraseError, match="excluded"):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), target],
                preparation_factory=world.factory,
            )
        assert world.events == []


def test_device_removal_during_offline_preparation_never_restores_by_disk_number():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)
        removed = False

        def transition(identity, offline):
            nonlocal removed
            world.events.append("offline" if offline else "online")
            if offline:
                removed = True
            else:
                raise AssertionError("removed disk must not be brought online")

        world.transition = transition
        world.inventory = lambda: [] if removed else [world.row.copy()]
        data = bytearray(b"X" * 4096)
        with pytest.raises(EraseError, match="missing"):
            clear_with_fakes(
                target, protected, reports,
                inventory=lambda: [disk(0)] if removed else [disk(0), target],
                data=data, preparation_factory=world.factory,
            )
        assert data == b"X" * 4096
        assert world.events.count("offline") == 1
        assert "online" not in world.events
        record = reports.list_reports()[0][1]
        assert record["status"] == "partial_or_unknown"
        assert record["disk_preparation"]["restoration"] == "failed_or_indeterminate"


def test_offline_transition_can_remove_volume_paths_without_changing_hardware():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(model="SanDisk CFast SDDR-299", removable=False, mounted_volumes=(
            "\\\\?\\Volume{12345678-1234-1234-1234-123456789abc}\\",
        ))
        media = EraseMediaIdentity("CFast card", "CARD-ONE", "1.0", 4096)
        world = OfflineWorld(target)
        original_transition = world.transition

        def transition(identity, offline):
            original_transition(identity, offline)
            world.target = replace(world.target, mounted_volumes=() if offline else target.mounted_volumes)

        world.transition = transition
        result, _data, _events = clear_with_fakes(
            target, protected, reports, inventory=lambda: [disk(0), world.target],
            media=media, media_probe=lambda _disk: media,
            preparation_factory=world.factory,
        )
        assert result.status == "completed_clear"
        assert world.row["offline"] is False


def test_non_cfast_volume_identity_change_blocks_clear():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False, mounted_volumes=(
            "\\\\?\\Volume{12345678-1234-1234-1234-123456789abc}\\",
        ))
        world = OfflineWorld(target)
        original_transition = world.transition

        def transition(identity, offline):
            original_transition(identity, offline)
            if offline:
                world.target = replace(world.target, mounted_volumes=())

        world.transition = transition
        data = bytearray(b"X" * 4096)
        with pytest.raises(EraseError, match="classification changed"):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), world.target],
                data=data, preparation_factory=world.factory,
            )
        assert data == b"X" * 4096
        assert reports.list_reports()[0][1]["status"] == "partial_or_unknown"


def test_disk_coming_online_again_before_write_aborts_clear():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        target = disk(removable=False)
        world = OfflineWorld(target)
        original_inventory = world.inventory
        queries = 0

        def inventory():
            nonlocal queries
            queries += 1
            if queries == 3:
                world.row["offline"] = False
            return original_inventory()

        world.inventory = inventory
        data = bytearray(b"X" * 4096)
        with pytest.raises(EraseError, match="not verified offline"):
            clear_with_fakes(
                target, protected, reports, inventory=lambda: [disk(0), target],
                data=data, preparation_factory=world.factory,
            )
        assert data == b"X" * 4096
        record = reports.list_reports()[0][1]
        assert record["status"] == "partial_or_unknown"
        assert record["disk_preparation"]["restoration"] == "failed_or_indeterminate"


def test_completed_clear_named_only_after_verification_and_report_size_limited():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        result, _, _ = clear_with_fakes(disk(), protected, reports)
        assert result.report_path.parent == reports.root / "Clear"
        assert result.report_path.name.startswith("Clear_Synthetic_Disk_SERIAL-3_")
        assert len(list((reports.root / "Clear").glob("*.json"))) == 1
        original = result.report_path.read_bytes()
        report = reports.load(result.report_path)
        report["notes"] = "X" * report_module.REPORT_LIMIT_BYTES
        with pytest.raises(EraseReportError, match="exceeds"):
            reports.save(disk(), report)
        assert result.report_path.read_bytes() == original


def test_protected_report_root_requires_exact_baseline_match(monkeypatch):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        monkeypatch.setattr(report_module, "ODIN_REPORT_ROOT", root)
        protected = ProtectedHardwareStore(root / "guarded_protected_hardware.json")
        report_disk = disk(1, system_reasons=("protected Windows storage",))
        protected.save([ProtectedRecord.from_disk(report_disk, "2026-12-15T00:00:00+00:00")])
        reports = EraseReportStore(
            root, disk_number_provider=lambda _path: 1,
            system_disk_provider=lambda: 0,
            inventory_provider=lambda: [disk(0), report_disk, disk(3)],
        )
        assert reports.ensure_root_safe() == 1
        reports.ensure_safe(disk(3))
        with pytest.raises(EraseReportError, match="selected target"):
            reports.ensure_safe(report_disk)
        changed = disk(1, location="different")
        reports.inventory_provider = lambda: [disk(0), changed, disk(3)]
        with pytest.raises(EraseReportError, match="baseline"):
            reports.ensure_root_safe()
        reports.inventory_provider = lambda: [disk(0), report_disk, report_disk]
        with pytest.raises(EraseReportError, match="ambiguous"):
            reports.ensure_root_safe()


def test_oversized_clear_record_is_rejected_before_disk_access():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        calls = []
        with pytest.raises(EraseReportError, match="exceeds"):
            run_clear(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", media_label="X" * report_module.REPORT_LIMIT_BYTES,
                should_cancel=lambda: False,
                inventory_provider=lambda: [disk(0), disk()],
                isolate_provider=lambda *_a, **_k: calls.append("isolate"),
                disk_factory=lambda *_a, **_k: calls.append("open"),
                bridge_probe=lambda: False,
            )
        assert calls == []
        assert not list((reports.root / "Clear").glob("*.json"))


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
                operator="Operator One", media_label="Synthetic software v1",
                should_cancel=lambda: False,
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


def test_clear_requires_operator_recorded_media_label_before_disk_access():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        accessed = []
        with pytest.raises(EraseError, match="media contents or label"):
            run_clear(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", media_label=" ", should_cancel=lambda: False,
                inventory_provider=lambda: accessed.append("inventory") or [disk(0), disk()],
                isolate_provider=lambda *_args, **_kwargs: accessed.append("isolate"),
                disk_factory=lambda *_args, **_kwargs: accessed.append("open"),
                bridge_probe=lambda: False,
            )
        assert accessed == []


def test_report_on_target_fails_before_isolation_or_write():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reports.disk_number_provider = lambda _path: 3
        reports.system_disk_provider = lambda: 3
        calls = []
        with pytest.raises(EraseReportError, match="selected target"):
            run_clear(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", media_label="Synthetic software v1",
                should_cancel=lambda: False,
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
                operator="Operator One", media_label="Synthetic software v1",
                should_cancel=lambda: False,
                inventory_provider=inventory,
                isolate_provider=lambda *_args, **_kwargs: (calls.append("isolate"), FakeLease())[1],
                disk_factory=lambda *_args, **_kwargs: calls.append("open"),
                bridge_probe=lambda: False,
            )
        assert calls == ["isolate"]
        report_files = list((reports.root / "Clear").glob("*.json"))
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
        with pytest.raises(EraseError, match="completed Clear"):
            prepare_destroy(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", continuity_confirmed=True,
                inventory_provider=lambda: [disk(0), disk()],
            )
        cleared, _data, _events = clear_with_fakes(disk(), protected, reports)
        result = prepare_destroy(
            disk(), protected, reports, confirmed_disk_number=3,
            operator="Operator One", clear_report_path=cleared.report_path,
            continuity_confirmed=True,
            inventory_provider=lambda: [disk(0), disk()],
        )
        assert result.status == "pending_physical_destruction"
        pending = reports.load(result.report_path)
        assert pending["clear_before_destroy"]["attempt_id"] == reports.load(
            cleared.report_path,
        )["attempt_id"]
        assert pending["media_label"]["text"] == "Synthetic software v1"
        assert pending["associated_smart_card"]["identity"] == "SMART-CARD-1"
        with pytest.raises(EraseError, match="evidence"):
            attest_destroy(disk(), reports, result.report_path,
                           operator="Operator One", evidence="", performed_by="Operator One",
                           method="Fragmented into pieces",
                           location="Workshop", performed_at="2026-12-15T04:00:00-06:00",
                           **ATTEST_EXTRA)
        with pytest.raises(EraseError, match="smart card destruction needs"):
            attest_destroy(
                disk(), reports, result.report_path, operator="Operator One",
                evidence="disposal-reference-123", method="Fragmented into pieces",
                performed_by="Operator One", location="Workshop",
                performed_at="2026-12-15T04:00:00-06:00",
                associated_smart_card_status="Destroyed", **ATTEST_EXTRA,
            )
        with pytest.raises(EraseError, match="not applicable"):
            attest_destroy(
                disk(), reports, result.report_path, operator="Operator One",
                evidence="disposal-reference-123", method="Fragmented into pieces",
                performed_by="Operator One", location="Workshop",
                performed_at="2026-12-15T04:00:00-06:00",
                associated_smart_card_status="Not applicable", **ATTEST_EXTRA,
            )
        completed = attest_destroy(
            disk(), reports, result.report_path, operator="Operator One",
            evidence="disposal-reference-123", method="Fragmented into pieces",
            performed_by="Operator One",
            location="Workshop", performed_at="2026-12-15T04:00:00-06:00",
            associated_smart_card_status="Destroyed",
            associated_smart_card_identity="SMART-CARD-1",
            associated_smart_card_evidence="smart-card-photo-1",
            **ATTEST_EXTRA,
        )
        assert completed.status == "operator_attested_destroyed"
        assert reports.load(completed.report_path)["destruction"]["method"] == "Fragmented into pieces"
        assert reports.load(completed.report_path)["destruction"]["associated_smart_card"] == {
            "identity": "SMART-CARD-1", "status": "Destroyed",
            "evidence_reference": "smart-card-photo-1",
        }
        assert reports.load(completed.report_path)["associated_smart_card"]["destruction_status"] == "Destroyed"
        with pytest.raises(EraseError, match="pending"):
            attest_destroy(disk(), reports, result.report_path,
                           operator="Operator One", evidence="again", method="Fragmented into pieces",
                           performed_by="Operator One", location="Workshop",
                           performed_at="2026-12-15T04:00:00-06:00", **ATTEST_EXTRA)


def test_smart_card_outcome_can_be_recorded_after_clear_without_destroying_disk():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        cleared, _data, _events = clear_with_fakes(disk(), protected, reports)
        with pytest.raises(EraseError, match="differs"):
            record_associated_smart_card_outcome(
                reports, cleared.report_path, operator="Operator One",
                printed_identity="OTHER-GAME", status="Destroyed",
                evidence_reference="photo-smart-1",
            )
        with pytest.raises(EraseError, match="evidence"):
            record_associated_smart_card_outcome(
                reports, cleared.report_path, operator="Operator One",
                printed_identity="SMART-CARD-1", status="Destroyed",
                evidence_reference="",
            )
        outcome = record_associated_smart_card_outcome(
            reports, cleared.report_path, operator="Operator One",
            printed_identity="SMART-CARD-1", status="Destroyed",
            evidence_reference="photo-smart-1",
        )
        report = reports.load(cleared.report_path)
        assert outcome["destruction_status"] == "Destroyed"
        assert report["status"] == "completed_clear"
        assert report["associated_smart_card"]["identity"] == "SMART-CARD-1"
        assert report["smart_card_outcomes"] == [outcome]
        assert not [item for _path, item in reports.list_reports(level="Destroy")]
        with pytest.raises(EraseError, match="already attested"):
            record_associated_smart_card_outcome(
                reports, cleared.report_path, operator="Operator One",
                printed_identity="SMART-CARD-1", status="Unknown",
                evidence_reference="",
            )


def test_unattached_media_records_clear_exception_without_claiming_clear():
    with tempfile.TemporaryDirectory() as folder:
        _protected, reports = stores(folder)
        pending = prepare_unattached_destroy(
            reports, operator="Operator One", description="Loose NAND chip",
            identifier="asset-42", clear_exception="No computer interface remains",
        )
        record = reports.load(pending.report_path)
        assert record["clear_before_destroy"]["status"] == "not_performed"
        assert record["status"] == "pending_physical_destruction"
        with pytest.raises(EraseError, match="time"):
            attest_destroy(
                None, reports, pending.report_path, operator="Operator One",
                evidence="photo-reference-42", method="Fragmented into pieces",
                performed_by="Operator One", location="Workshop",
                performed_at="2099-01-01T04:00:00-06:00", **ATTEST_EXTRA,
            )
        completed = attest_destroy(
            None, reports, pending.report_path, operator="Operator One",
            evidence="photo-reference-42", method="Fragmented into pieces",
            performed_by="Operator One", location="Workshop",
            performed_at="2026-12-15T04:00:00-06:00", **ATTEST_EXTRA,
        )
        assert completed.status == "operator_attested_destroyed"
        assert reports.load(completed.report_path)["clear_before_destroy"]["status"] == "not_performed"


def test_destroy_rejects_clear_report_from_another_disk_or_partial_attempt():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        other = disk(4)
        clear_other, _data, _events = clear_with_fakes(
            other, protected, reports, inventory=lambda: [disk(0), other],
        )
        with pytest.raises(EraseError, match="different disk"):
            prepare_destroy(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", clear_report_path=clear_other.report_path,
                continuity_confirmed=True,
                inventory_provider=lambda: [disk(0), disk()],
            )
        checks = iter([False, False, True, True])
        partial, _data, _events = clear_with_fakes(
            disk(), protected, reports, cancel=lambda: next(checks, True),
        )
        with pytest.raises(EraseError, match="incomplete"):
            prepare_destroy(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", clear_report_path=partial.report_path,
                continuity_confirmed=True,
                inventory_provider=lambda: [disk(0), disk()],
            )


def test_destroy_rechecks_protection_even_with_completed_clear():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        cleared, _data, _events = clear_with_fakes(disk(), protected, reports)
        blocked = disk(system_reasons=("Windows boot disk",))
        with pytest.raises(EraseError, match="excluded"):
            prepare_destroy(
                disk(), protected, reports, confirmed_disk_number=3,
                operator="Operator One", clear_report_path=cleared.report_path,
                continuity_confirmed=True,
                inventory_provider=lambda: [disk(0), blocked],
            )


def test_failed_clear_exception_remains_explicit_through_destruction():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        checks = iter([False, False, True, True])
        partial, _data, _events = clear_with_fakes(
            disk(), protected, reports, cancel=lambda: next(checks, True),
        )
        pending = prepare_failed_clear_destroy(
            reports, operator="Operator One", clear_report_path=partial.report_path,
            exception_reason="Media repeatedly disconnects during Clear",
        )
        record = reports.load(pending.report_path)
        assert record["clear_before_destroy"]["status"] == "failed_clear"
        assert record["clear_before_destroy"]["original_status"] == "partial_or_unverified"
        completed = attest_destroy(
            disk(), reports, pending.report_path, operator="Operator One",
            evidence="photo-43", method="Fragmented into pieces",
            performed_by="Operator One", location="Workshop",
            performed_at="2026-12-15T04:00:00-06:00", **ATTEST_EXTRA,
        )
        assert completed.status == "operator_attested_destroyed"
        assert reports.load(completed.report_path)["clear_before_destroy"]["status"] == "failed_clear"
        cleared, _data, _events = clear_with_fakes(disk(), protected, reports)
        with pytest.raises(EraseError, match="not a failed Clear"):
            prepare_failed_clear_destroy(
                reports, operator="Operator One", clear_report_path=cleared.report_path,
                exception_reason="No failure",
            )


def test_crystaldiskinfo_review_is_advisory_and_does_not_change_clear():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        cleared, _data, _events = clear_with_fakes(disk(), protected, reports)
        with pytest.raises(EraseError, match="match"):
            record_clear_health_review(
                reports, cleared.report_path, operator="Operator One",
                observed_identity="Synthetic Disk SERIAL-3", health_status="Good",
                reallocated_raw="000000000000", evidence_reference="screenshot-1",
                identity_match_attested=False,
            )
        with pytest.raises(EraseError, match="Header is missing"):
            record_clear_health_review(
                reports, cleared.report_path, operator="Operator One",
                observed_identity="Synthetic Disk SERIAL-3", health_status="Good",
                reallocated_raw="000000000000",
                evidence_reference=erase_module.EMBEDDED_CDI_HEADER_REFERENCE,
                identity_match_attested=True,
            )
        with pytest.raises(EraseError, match="Header differs"):
            record_clear_health_review(
                reports, cleared.report_path, operator="Operator One",
                observed_identity="Synthetic Disk SERIAL-3", health_status="Good",
                reallocated_raw="000000000000",
                evidence_reference=erase_module.EMBEDDED_CDI_HEADER_REFERENCE,
                identity_match_attested=True,
                header_lines=("(03) Other Disk", "Model : Other Disk",
                              "Serial Number : OTHER", "Health Status : Good"),
            )
        good = record_clear_health_review(
            reports, cleared.report_path, operator="Operator One",
            observed_identity="Synthetic Disk SERIAL-3", health_status="Good",
            reallocated_raw="000000000000", evidence_reference="screenshot-1",
            identity_match_attested=True,
        )
        assert good["recommendation"] == "no_reported_health_trigger"
        caution = record_clear_health_review(
            reports, cleared.report_path, operator="Operator One",
            observed_identity="Synthetic Disk SERIAL-3", health_status="Caution",
            reallocated_raw="000000000001", evidence_reference="screenshot-2",
            identity_match_attested=True,
        )
        assert caution["recommendation"] == "destroy_recommended_for_health_review"
        report = reports.load(cleared.report_path)
        assert report["status"] == "completed_clear"
        assert len(report["health_reviews"]) == 2


def test_known_cfast_reader_cannot_clear_by_reader_identity_alone():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        with pytest.raises(EraseError, match="card identity"):
            clear_with_fakes(
                reader, protected, reports, inventory=lambda: [disk(0), reader],
            )
        assert not list(reports.root.glob("*.json"))


def test_windows_sat_identity_uses_only_ata_identify(tmp_path, monkeypatch):
    executable = tmp_path / "smartctl.exe"
    executable.write_bytes(b"synthetic executable")
    monkeypatch.setattr(erase_module, "SMARTCTL_EXE", executable)
    commands = []
    payload = {
        "smartctl": {"exit_status": 0}, "model_name": "CFast 3ME4",
        "serial_number": "YCA12403180091506", "firmware_version": "L19325G",
        "user_capacity": {"bytes": 4096},
    }

    def run(command, **kwargs):
        commands.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

    monkeypatch.setattr(erase_module.subprocess, "run", run)
    reader = disk(model="SanDisk CFast SDDR-299")
    media = identify_cfast_media(reader)
    assert media == EraseMediaIdentity("CFast 3ME4", "YCA12403180091506", "L19325G", 4096)
    assert commands[0][0][1:] == ["--json", "-i", "-d", "sat", "/dev/pd3"]
    assert commands[0][1]["timeout"] == 15
    payload["user_capacity"]["bytes"] = 8192
    with pytest.raises(EraseError, match="capacity"):
        identify_cfast_media(reader)
    payload["user_capacity"] = None
    with pytest.raises(EraseError, match="incomplete"):
        identify_cfast_media(reader)


def test_adapter_descriptor_reports_maximum_transfer_without_disk_reads():
    class FakeDevice:
        def _ioctl(self, code, output, query):
            assert code == erase_module.pyimager.IOCTL_STORAGE_QUERY_PROPERTY
            assert struct.unpack_from("<II", query.raw) == (1, 0)
            descriptor = struct.pack("<IIIII", 32, 32, 524288, 0xFFFFFFFF, 3)
            ctypes.memmove(output, descriptor, len(descriptor))
            return True, 32

    maximum = erase_module.pyimager.Win32Disk.adapter_max_transfer_bytes.fget(FakeDevice())
    assert maximum == 524288


def test_cfast_clear_caps_write_and_read_requests_to_adapter_limit():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299", size_bytes=1 << 20)
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 1 << 20)
        requests = []

        class LimitedDisk(FakeDisk):
            def write(self, block):
                requests.append(("write", len(block)))
                assert len(block) <= self.adapter_max_transfer_bytes
                return super().write(block)

            def read(self, count):
                requests.append(("read", count))
                assert count <= self.adapter_max_transfer_bytes
                return super().read(count)

        result, _data, _events = clear_with_fakes(
            reader, protected, reports,
            inventory=lambda: [disk(0), reader], data=bytearray(b"X" * (1 << 20)),
            media=media, media_probe=lambda _disk: media, fake_disk_type=LimitedDisk,
        )
        assert result.status == "completed_clear"
        assert requests == [("write", 524288)] * 2 + [("read", 524288)] * 2
        assert reports.load(result.report_path)["transfer_bytes"] == 524288


def test_cfast_clear_fails_before_write_if_adapter_limit_is_unavailable():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        original = bytearray(b"X" * 4096)

        class NoLimitDisk(FakeDisk):
            def __init__(self, data, write=False):
                super().__init__(data, write=write, transfer_limit=None)

        with pytest.raises(EraseError, match="transfer limit") as failure:
            clear_with_fakes(
                reader, protected, reports, inventory=lambda: [disk(0), reader],
                data=original, media=media, media_probe=lambda _disk: media,
                fake_disk_type=NoLimitDisk,
            )
        assert original == b"X" * 4096
        assert "(report:" in str(failure.value)
        assert reports.list_reports()[0][1]["status"] == "failed_before_change"


def test_cfast_clear_pins_card_and_blocks_swap_before_first_write():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        seen = []

        def same_card(_disk):
            seen.append("identify")
            return media

        result, data, _events = clear_with_fakes(
            reader, protected, reports, inventory=lambda: [disk(0), reader],
            media=media, media_probe=same_card,
        )
        assert result.status == "completed_clear"
        assert data == bytes(4096)
        assert len(seen) >= 3
        assert reports.load(result.report_path)["target"]["media_identity"]["serial"] == "CARD-ONE"
        with pytest.raises(EraseError, match="different disk"):
            prepare_destroy(
                reader, protected, reports, confirmed_disk_number=3,
                operator="Operator One", clear_report_path=result.report_path,
                continuity_confirmed=True, inventory_provider=lambda: [disk(0), reader],
                expected_media_identity=replace(media, serial="CARD-TWO"),
                media_probe=lambda _disk: replace(media, serial="CARD-TWO"),
            )
        pending = prepare_destroy(
            reader, protected, reports, confirmed_disk_number=3,
            operator="Operator One", clear_report_path=result.report_path,
            continuity_confirmed=True, inventory_provider=lambda: [disk(0), reader],
            expected_media_identity=media, media_probe=lambda _disk: media,
        )
        assert reports.load(pending.report_path)["target"]["media_identity"]["serial"] == "CARD-ONE"
        with pytest.raises(EraseError, match="CFast serial"):
            record_clear_health_review(
                reports, result.report_path, operator="Operator One",
                observed_identity="Other card", health_status="Good",
                reallocated_raw="0", evidence_reference="screenshot",
                identity_match_attested=True,
            )

        changed = bytearray(b"X" * 4096)
        calls = 0

        def swapped(_disk):
            nonlocal calls
            calls += 1
            return media if calls < 3 else replace(media, serial="CARD-TWO")

        with pytest.raises(EraseError, match="identity changed"):
            run_clear(
                reader, protected, reports, confirmed_disk_number=3,
                operator="Operator One", media_label="Synthetic software v1",
                should_cancel=lambda: False,
                inventory_provider=lambda: [disk(0), reader],
                isolate_provider=lambda *_args, **_kwargs: FakeLease(),
                disk_factory=lambda _path, write=False: FakeDisk(changed, write=write),
                flush_provider=lambda _disk: None, bridge_probe=lambda: False,
                expected_media_identity=media, media_probe=swapped,
                preparation_factory=FakePreparation,
            )
        assert changed == b"X" * 4096
        statuses = [report["status"] for _path, report in reports.list_reports()]
        assert "failed_before_change" in statuses


def test_first_write_not_ready_reisolates_and_revalidates_before_retry():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        write_calls = []
        identity_checks = []

        class TransientDisk(FakeDisk):
            def write(self, block):
                write_calls.append(len(block))
                if len(write_calls) == 1:
                    error = OSError("synthetic device not ready")
                    error.winerror = 21
                    raise error
                return super().write(block)

        def probe(_disk):
            identity_checks.append("identified")
            return media

        result, data, events = clear_with_fakes(
            reader, protected, reports, inventory=lambda: [disk(0), reader],
            media=media, media_probe=probe, fake_disk_type=TransientDisk,
        )
        assert result.status == "completed_clear"
        assert data == bytes(4096)
        assert write_calls == [4096, 4096]
        assert events == ["isolate", "write_open", "isolate", "write_open", "flush", "read_open"]
        assert len(identity_checks) >= 5
        report = reports.load(result.report_path)
        assert report["bytes_written"] == report["bytes_verified"] == 4096
        assert report["write_retries"][0]["offset"] == 0
        assert "device not ready" in report["write_retries"][0]["error"]


def test_first_write_not_ready_blocks_changed_card_before_retry():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        data = bytearray(b"X" * 4096)
        write_calls = []
        identity_checks = 0

        class TransientDisk(FakeDisk):
            def write(self, block):
                write_calls.append(len(block))
                error = OSError("synthetic device not ready")
                error.winerror = 21
                raise error

        def probe(_disk):
            nonlocal identity_checks
            identity_checks += 1
            return media if identity_checks < 4 else replace(media, serial="CARD-TWO")

        with pytest.raises(EraseError, match="identity changed"):
            clear_with_fakes(
                reader, protected, reports, inventory=lambda: [disk(0), reader],
                data=data, media=media, media_probe=probe, fake_disk_type=TransientDisk,
            )
        assert write_calls == [4096]
        assert data == b"X" * 4096
        report = reports.list_reports()[0][1]
        assert report["status"] == "partial_or_unknown"
        assert report["bytes_written"] == report["bytes_verified"] == 0


def test_repeated_first_write_not_ready_stays_indeterminate():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        writes = []

        class UnreadyDisk(FakeDisk):
            def write(self, block):
                writes.append(len(block))
                error = OSError("synthetic device not ready")
                error.winerror = 21
                raise error

        with pytest.raises(EraseError, match="device not ready"):
            clear_with_fakes(
                reader, protected, reports, inventory=lambda: [disk(0), reader],
                media=media, media_probe=lambda _disk: media, fake_disk_type=UnreadyDisk,
            )
        assert writes == [4096, 4096]
        report = reports.list_reports()[0][1]
        assert report["status"] == "partial_or_unknown"
        assert report["bytes_written"] == report["bytes_verified"] == 0
        assert len(report["write_retries"]) == 1


def test_cancel_during_first_write_retry_does_not_reopen_target():
    with tempfile.TemporaryDirectory() as folder:
        protected, reports = stores(folder)
        reader = disk(model="SanDisk CFast SDDR-299")
        media = EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        stopped = False

        class UnreadyDisk(FakeDisk):
            def write(self, _block):
                error = OSError("synthetic device not ready")
                error.winerror = 21
                raise error

        def stop_during_wait(_seconds):
            nonlocal stopped
            stopped = True

        result, _data, events = clear_with_fakes(
            reader, protected, reports, inventory=lambda: [disk(0), reader],
            media=media, media_probe=lambda _disk: media, fake_disk_type=UnreadyDisk,
            cancel=lambda: stopped, retry_wait=stop_during_wait,
        )
        assert result.status == "partial_or_unverified"
        assert events == ["isolate", "write_open"]
        assert reports.load(result.report_path)["bytes_written"] == 0


def test_windows_error_exposes_code_for_guarded_retry(monkeypatch):
    monkeypatch.setattr(erase_module.pyimager.ctypes, "get_last_error", lambda: 21)
    error = erase_module.pyimager._err("synthetic write failure")
    assert error.winerror == 21
    assert "err=21" in str(error)
