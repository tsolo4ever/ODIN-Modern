"""UI safety gates for guarded erase; all targets and workers are synthetic."""

from __future__ import annotations

import sys
import json
import uuid
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
import ttkbootstrap as ttk

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from erase_report import EraseReportStore  # noqa: E402
from guarded_flash_safety import (  # noqa: E402
    DiskIdentity,
    EligibilityDecision,
    ProtectedHardwareStore,
    ProtectedRecord,
)
from ui import guarded_multi_erase as erase_ui  # noqa: E402
from ui.erase_authorization_dialog import EraseAuthorizationDialog  # noqa: E402
from ui.guarded_single_flash import MODE_MULTI  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def root():
    window = ttk.Window(themename="darkly")
    window.withdraw()
    yield window
    window.destroy()


def disk(number: int, *, system: bool = False) -> DiskIdentity:
    return DiskIdentity(
        disk_number=number, unique_id=f"synthetic-{number}",
        serial=f"SERIAL-{number}", model="Synthetic USB", manufacturer="Test",
        size_bytes=4096, bus_type=7, bus_name="USB",
        device_path=f"synthetic-path-{number}", location=f"test-port-{number}",
        removable=False,
        system_reasons=("Windows system disk",) if system else (),
    )


def frame(root, tmp_path):
    protected = disk(0, system=True)
    store = ProtectedHardwareStore(tmp_path / "protected.json")
    store.save([ProtectedRecord.from_disk(protected, "2026-12-15T00:00:00+00:00")])
    reports = EraseReportStore(
        tmp_path / "reports", disk_number_provider=lambda _path: 0,
        system_disk_provider=lambda: 0,
    )
    panel = erase_ui.GuardedMultiEraseFrame(root, store=store, reports=reports)
    panel._active = True
    panel._baseline_ready = True
    panel._show_targets([
        EligibilityDecision(protected, False, ("protected",)),
        EligibilityDecision(disk(2), True),
        EligibilityDecision(disk(3), True),
    ])
    return panel


def test_protected_target_excluded_and_purge_cannot_start(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    try:
        assert [item.disk_number for item in panel._disks] == [2, 3]
        monkeypatch.setattr(
            erase_ui, "EraseWorker",
            lambda *_args, **_kwargs: pytest.fail("Purge constructed an erase worker"),
        )
        panel._level_var.set("Purge")
        panel._on_level_change()
        assert all(str(row._btn.cget("state")) == "disabled" for row in panel._slots)
        panel._start_all()
        assert not panel._queue and not panel._workers
    finally:
        panel.destroy()


def test_connected_destroy_requires_completed_clear(root, tmp_path):
    panel = frame(root, tmp_path)
    try:
        panel._operator_var.set("Synthetic operator")
        panel._level_var.set("Destroy")
        panel._on_level_change()
        assert all(str(row._btn.cget("state")) == "disabled" for row in panel._slots)
        panel._start_all()
        assert not panel._queue and not panel._workers
        assert not list(panel._reports.root.glob("*.json"))
    finally:
        panel.destroy()


def test_cfast_reader_is_excluded_without_card_identity(root, tmp_path):
    panel = frame(root, tmp_path)
    try:
        panel._clear_slots()
        reader = disk(2)
        reader = DiskIdentity(**{**asdict(reader), "model": "SanDisk CFast SDDR-299"})
        panel._show_targets([EligibilityDecision(reader, True)])
        assert not panel._disks
        assert "inserted card identity was not verified" in panel._log_box.get("1.0", "end")
    finally:
        panel.destroy()


def test_cfast_card_identity_is_shown_and_typed_before_queue(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    try:
        panel._clear_slots()
        reader = disk(2)
        reader = DiskIdentity(**{
            **asdict(reader), "model": "SanDisk CFast SDDR-299",
            "mounted_volumes": ("E:\\",),
        })
        media = erase_ui.EraseMediaIdentity("CFast 3ME4", "CARD-ONE", "L19325G", 4096)
        monkeypatch.setattr(
            erase_ui, "list_guarded_candidates",
            lambda _store: [EligibilityDecision(reader, True)],
        )
        monkeypatch.setattr(erase_ui, "identify_cfast_media", lambda _disk: media)
        panel._show_targets(panel._scan_targets())
        assert panel._media_by_slot == [media]
        assert "CARD-ONE" in panel._slots[0]._info_var.get()
        assert "E:\\" not in panel._slots[0]._info_var.get()
        assert panel._slots[0]._pbar.grid_info()["row"] == 0
        assert panel._slots[0]._btn.grid_info()["row"] == 0
        assert panel._slots[0]._verify_btn.grid_info()["row"] == 0
        assert panel._slots[0].grid_slaves(row=0, column=2)[0].cget("wraplength") == 200
        copy_button = next(
            child for child in panel._slots[0].winfo_children()
            if isinstance(child, ttk.Button) and child.cget("text") == "Copy ID"
        )
        assert copy_button.grid_info()["row"] == 0
        assert copy_button.grid_info()["column"] == 5
        root.update_idletasks()
        assert panel._slots[0].winfo_reqwidth() <= 740
        copy_button.invoke()
        assert root.clipboard_get() == "2 CARD-ONE"
        assert not panel._queue and not panel._workers
        panel._operator_var.set("Synthetic operator")
        answers = iter([
            "Bank Buster 1.02-68645", "photo-1", "game ID 1.02-68645",
            "Bank Buster 1.02-68645", "photo-1", "game ID 1.02-68645",
        ])
        authorization = iter(["2", "2 CARD-ONE"])
        monkeypatch.setattr(erase_ui.simpledialog, "askstring", lambda *_a, **_k: next(answers))
        monkeypatch.setattr(
            erase_ui, "ask_guarded_authorization", lambda *_a, **_k: next(authorization),
        )
        assert panel._authorize(0) is None
        approved = panel._authorize(0)
        assert approved[5] == media
        assert approved[6:] == (
            "Bank Buster 1.02-68645", "photo-1", "game ID 1.02-68645",
        )
    finally:
        panel.destroy()


def test_authorization_dialog_copies_id_but_does_not_submit(root):
    dialog = EraseAuthorizationDialog(
        root, title="Authorize Clear", message="Synthetic target",
        expected_text="2 CARD-ONE",
    )
    try:
        assert dialog.cget("background") == ttk.Style().colors.bg
        assert dialog._id_entry.get() == "2 CARD-ONE"
        dialog._copy_button.invoke()
        assert root.clipboard_get() == "2 CARD-ONE"
        assert dialog.result is None
        dialog._entry.insert(0, "2 CARD-ONE")
        dialog._authorize()
        assert dialog.result == "2 CARD-ONE"
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_erase_canvas_and_log_follow_dark_theme(root, tmp_path):
    panel = frame(root, tmp_path)
    try:
        colors = ttk.Style().colors
        expected = getattr(colors, "inputbg", colors.bg)
        assert panel._slots_canvas.cget("background") == expected
        assert int(panel._slots_canvas.cget("height")) == 230
        assert panel._log_box.cget("background") == expected
        assert panel._log_box.cget("foreground") == getattr(colors, "inputfg", colors.fg)
        panel._log_toggle.invoke()
        assert panel._log_toggle.cget("text") == "Show Log"
        assert panel._log_box.frame.winfo_manager() == ""
        panel._log("Entry recorded while hidden")
        panel._log_toggle.invoke()
        assert panel._log_toggle.cget("text") == "Hide Log"
        assert panel._log_box.frame.winfo_manager() == "grid"
        assert "Entry recorded while hidden" in panel._log_box.get("1.0", "end")
    finally:
        panel.destroy()


def test_saved_clear_reenables_destroy_after_target_refresh(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    try:
        target = panel._disks[0]
        identity = asdict(target)
        identity["stable_key"] = target.stable_key
        identity["descriptor_key"] = target.descriptor_key
        clear = {
            "schema_version": 1, "attempt_id": str(uuid.uuid4()),
            "started_utc": "2026-12-15T08:00:00+00:00",
            "completed_utc": "2026-12-15T08:01:00+00:00",
            "level": "Clear", "status": "completed_clear", "target": identity,
            "bytes_written": target.size_bytes, "bytes_verified": target.size_bytes,
        }
        path = panel._reports.save(target, clear)
        panel._clear_slots()
        panel._show_targets([EligibilityDecision(target, True)])
        panel._operator_var.set("Synthetic operator")
        panel._level_var.set("Destroy")
        panel._on_level_change()
        assert str(panel._slots[0]._btn.cget("state")) == "normal"
        monkeypatch.setattr(erase_ui, "ask_guarded_authorization", lambda *_a, **_k: "2")
        assert panel._authorize(0)[4] == path
        panel._open_health_review(path)
        assert panel._health_window.winfo_exists()
        assert panel._health_window.cget("background") == ttk.Style().colors.bg
        heading = panel._health_window.grid_slaves(row=0, column=0)[0]
        assert "completed; full read-back passed" in heading.cget("text")
        paste_button = panel._health_window.grid_slaves(row=7, column=0)[0]
        paste_button.invoke()
        paste_window = next(
            child for child in panel._health_window.winfo_children()
            if isinstance(child, erase_ui.CrystalDiskInfoPasteDialog)
        )
        assert paste_window.cget("background") == ttk.Style().colors.bg
        synthetic_report = (
            "CrystalDiskInfo 9.9.2 x64\n"
            + "-" * 60 + "\n(01) Windows Disk\n" + "-" * 60 + "\n"
            "Model : Windows Disk\nSerial Number : SYSTEM-1\nHealth Status : Bad\n"
            "05 100 100 __1 000000000099 Reallocated Sectors Count\n"
            + "-" * 60 + "\n(02) Synthetic USB\n" + "-" * 60 + "\n"
            "Model : Synthetic USB\nSerial Number : SERIAL-2\nHealth Status : Good\n"
            "Drive Letter : \n\n-- S.M.A.R.T. --------------------------------\n"
            "05 100 100 __1 000000000000 Reallocated Sectors Count\n"
        )
        paste_window.text_box.insert("1.0", synthetic_report)
        paste_window.parse_button.invoke()
        assert not paste_window.winfo_exists()
        assert panel._health_window.grid_slaves(row=1, column=1)[0].get() == (
            "Synthetic USB serial SERIAL-2"
        )
        assert panel._health_window.grid_slaves(row=2, column=1)[0].get() == "Good"
        assert panel._health_window.grid_slaves(row=3, column=1)[0].get() == "000000000000"
        assert panel._health_window.grid_slaves(row=4, column=1)[0].get() == (
            erase_ui.EMBEDDED_CDI_HEADER_REFERENCE
        )
        assert not panel._health_window.grid_slaves(row=6, column=0)[0].instate(["selected"])
        assert "health_reviews" not in panel._reports.load(path)
        panel._health_window.grid_slaves(row=6, column=0)[0].invoke()
        monkeypatch.setattr(erase_ui.messagebox, "showinfo", lambda *_a, **_k: None)
        panel._health_window.grid_slaves(row=7, column=1)[0].invoke()
        review = panel._reports.load(path)["health_reviews"][-1]
        assert review["evidence_reference"] == erase_ui.EMBEDDED_CDI_HEADER_REFERENCE
        assert "Serial Number : SERIAL-2" in review["Header"]
        assert all("SYSTEM-1" not in line for line in review["Header"])
        assert all(not line.startswith("05 ") for line in review["Header"])
    finally:
        panel.destroy()


def test_matching_smart_card_outcome_is_saved_on_clear_record(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    try:
        target = panel._disks[0]
        identity = asdict(target)
        identity["stable_key"] = target.stable_key
        identity["descriptor_key"] = target.descriptor_key
        clear = {
            "schema_version": 1, "attempt_id": str(uuid.uuid4()),
            "started_utc": "2026-12-15T08:00:00+00:00",
            "completed_utc": "2026-12-15T08:01:00+00:00",
            "level": "Clear", "status": "completed_clear", "target": identity,
            "bytes_written": target.size_bytes, "bytes_verified": target.size_bytes,
            "media_label": {"text": "Bank Buster 1.02-68645", "evidence_reference": "label-photo"},
            "associated_smart_card": {
                "identity": "1.02-68645", "destruction_status": "not_attested",
            },
        }
        path = panel._reports.save(target, clear)
        panel._operator_var.set("")
        monkeypatch.setattr(erase_ui.messagebox, "askyesno", lambda *_a, **_k: True)
        panel._open_records(path)
        columns = ("target", "level", "clear", "status", "created")
        assert all(not panel._records_tree.column(key, "stretch") for key in columns)
        assert all(str(panel._records_tree.column(key, "anchor")) == "w" for key in columns)
        assert all(str(panel._records_tree.heading(key, "anchor")) == "w" for key in columns)
        assert panel._records_tree.column("created", "width") > panel._records_tree.column("level", "width")
        assert sum(panel._records_tree.column(key, "width") for key in columns) < 940
        colors = ttk.Style().colors
        assert panel._records_window.cget("background") == colors.bg
        assert panel._procedure_text.cget("background") == getattr(colors, "inputbg", colors.bg)
        assert "1.02-68645" in panel._record_detail.get()
        assert panel._destroy_fields["associated_smart_card_identity"].get() == "1.02-68645"
        panel._destroy_fields["performed_by"].set("156798")
        panel._destroy_fields["associated_smart_card_status"].set("Destroyed")
        panel._destroy_fields["associated_smart_card_evidence"].set("chip-photo")
        panel._record_smart_card_outcome()
        saved = panel._reports.load(path)
        assert saved["status"] == "completed_clear"
        assert saved["associated_smart_card"]["destruction_status"] == "Destroyed"
        assert saved["associated_smart_card"]["recorded_by"] == "156798"
        assert saved["associated_smart_card"]["destruction_evidence_reference"] == "chip-photo"
    finally:
        panel.destroy()


def test_records_form_uses_four_columns_and_leaves_room_for_multiple_rows(root, tmp_path):
    panel = frame(root, tmp_path)
    try:
        target = panel._disks[0]
        identity = asdict(target)
        identity["stable_key"] = target.stable_key
        identity["descriptor_key"] = target.descriptor_key
        for index in range(8):
            panel._reports.save(target, {
                "schema_version": 1, "attempt_id": str(uuid.uuid4()),
                "started_utc": f"2026-12-15T08:{index:02d}:00+00:00",
                "completed_utc": f"2026-12-15T08:{index:02d}:30+00:00",
                "level": "Clear", "status": "completed_clear", "target": identity,
                "bytes_written": target.size_bytes, "bytes_verified": target.size_bytes,
            })
        panel._open_records()
        window = panel._records_window
        window.geometry("1598x875")
        window.deiconify()
        window.update()
        assert not panel._attestation_frame.winfo_ismapped()
        assert not panel._record_detail_label.winfo_ismapped()
        assert not panel._unattached_frame.winfo_ismapped()
        assert len(panel._records_tree.get_children()) == 8
        list_height = panel._records_tree.winfo_height()
        assert list_height >= 300
        panel._records_tree.selection_set(panel._records_tree.get_children()[0])
        panel._records_tree.event_generate("<<TreeviewSelect>>")
        window.update()
        form = panel._attestation_frame
        assert form.winfo_ismapped()
        assert form.winfo_reqwidth() <= 920
        assert str(form.grid_slaves(row=0, column=1)[0].cget("textvariable")) == str(
            panel._destroy_fields["method"]
        )
        assert str(form.grid_slaves(row=0, column=3)[0].cget("textvariable")) == str(
            panel._destroy_fields["performed_by"]
        )
        selected_height = panel._records_tree.winfo_height()
        assert selected_height >= 120
        window.geometry("880x590")
        window.update()
        assert window.minsize() == (880, 590)
        assert form.winfo_x() + form.winfo_width() <= window.winfo_width()
        assert form.winfo_y() + form.winfo_height() <= window.winfo_height()
        panel._deselect_record_button.invoke()
        window.update()
        assert not panel._records_tree.selection()
        assert not form.winfo_ismapped()
        assert panel._records_tree.winfo_height() > selected_height
        panel._show_unattached_media()
        window.update()
        assert panel._unattached_frame.winfo_ismapped()
        assert not panel._records_tree.selection()
    finally:
        panel.destroy()


def test_unattached_destruction_record_survives_without_disk(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    try:
        panel._operator_var.set("Synthetic operator")
        monkeypatch.setattr(erase_ui.messagebox, "askyesno", lambda *_a, **_k: True)
        panel._open_records()
        panel._unattached_fields["description"].set("Loose flash chip")
        panel._unattached_fields["identifier"].set("asset-42")
        panel._unattached_fields["reason"].set("No usable computer interface")
        panel._prepare_unattached()
        assert len(panel._record_rows) == 1
        path, pending = next(iter(panel._record_rows.values()))
        assert pending["clear_before_destroy"]["status"] == "not_performed"
        panel._clear_slots()
        panel._operator_var.set("")
        panel._destroy_fields["method"].set("Fragmented into pieces")
        panel._destroy_fields["performed_by"].set("Synthetic operator")
        panel._destroy_fields["performed_at"].set("2026-12-15T04:00:00-06:00")
        panel._destroy_fields["location"].set("Workshop")
        panel._destroy_fields["evidence"].set("photo-42")
        panel._destroy_fields["media_identity"].set("Test loose flash chip asset-42")
        panel._procedure_text.insert("1.0", "Operator-entered procedure for test media")
        panel._attest_selected_record()
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["status"] == "operator_attested_destroyed"
        assert saved["attested_by"] == "Synthetic operator"
    finally:
        panel.destroy()


def test_failed_clear_exception_is_linked_in_records_ui(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    try:
        target = panel._disks[0]
        identity = asdict(target)
        identity["stable_key"] = target.stable_key
        identity["descriptor_key"] = target.descriptor_key
        failed = {
            "schema_version": 1, "attempt_id": str(uuid.uuid4()),
            "started_utc": "2026-12-15T08:00:00+00:00",
            "completed_utc": "2026-12-15T08:01:00+00:00",
            "level": "Clear", "status": "partial_or_unverified", "target": identity,
            "bytes_written": 512, "bytes_verified": 0,
        }
        path = panel._reports.save(target, failed)
        panel._operator_var.set("Synthetic operator")
        monkeypatch.setattr(erase_ui.simpledialog, "askstring", lambda *_a, **_k: "Card disconnects")
        monkeypatch.setattr(erase_ui.messagebox, "askyesno", lambda *_a, **_k: True)
        panel._open_records(path)
        panel._prepare_failed_clear()
        pending = [item for _path, item in panel._record_rows.values()
                   if item["level"] == "Destroy"]
        assert len(pending) == 1
        assert pending[0]["clear_before_destroy"]["status"] == "failed_clear"
        assert pending[0]["clear_before_destroy"]["attempt_id"] == failed["attempt_id"]
    finally:
        panel.destroy()


def test_start_all_requires_each_disk_number(root, tmp_path, monkeypatch):
    panel = frame(root, tmp_path)
    started = []
    prompts = []

    class FakeWorker:
        def __init__(self, _root, target, *_args, **_kwargs):
            self.target = target

        def start(self):
            started.append(self.target.disk_number)

        def stop(self):
            pass

        def join(self):
            pass

    answers = iter(["Software A", "", "", "Software B", "", ""])
    authorization = iter(["2", "wrong"])

    def answer(_title, prompt, **_kwargs):
        prompts.append(prompt)
        return next(answers)

    def authorize(_parent, *, message, **_kwargs):
        prompts.append(message)
        return next(authorization)

    try:
        monkeypatch.setattr(erase_ui, "EraseWorker", FakeWorker)
        monkeypatch.setattr(erase_ui.simpledialog, "askstring", answer)
        monkeypatch.setattr(erase_ui, "ask_guarded_authorization", authorize)
        panel._operator_var.set("Synthetic operator")
        panel._start_all()
        assert len(prompts) == 8
        assert "Disk 2" in prompts[0] and "Disk 3" in prompts[4]
        assert started == [2]
        assert set(panel._workers) == {0}
    finally:
        panel.stop_all_and_join()
        panel.destroy()


def test_mode_switch_only_activates_erase_panel(monkeypatch):
    events = []

    class ModeVar:
        value = erase_ui.MODE_ERASE

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    def fake_panel(name, busy=False):
        return SimpleNamespace(
            busy=busy,
            grid=lambda: events.append((name, "show")),
            grid_remove=lambda: events.append((name, "hide")),
            activate=lambda: events.append((name, "activate")),
            deactivate=lambda: events.append((name, "deactivate")),
        )

    erase = fake_panel("erase")
    window = SimpleNamespace(
        _active_mode=MODE_MULTI, _mode_var=ModeVar(),
        _guarded_frame=fake_panel("single"), _erase_frame=erase,
        _multi_widgets=(fake_panel("multi"),),
        on_request_guarded_mode=lambda: (True, ""),
        on_guarded_mode_entered=lambda: events.append(("guarded", "entered")),
        on_multi_mode_entered=lambda: events.append(("multi", "entered")),
    )
    MainWindow._on_mode_change(window)
    assert window._active_mode == erase_ui.MODE_ERASE
    assert events == [
        ("guarded", "entered"), ("multi", "hide"),
        ("erase", "show"), ("erase", "activate"),
    ]
    erase.busy = True
    window._mode_var.set(MODE_MULTI)
    monkeypatch.setattr("ui.main_window.messagebox.showwarning", lambda *_a, **_k: None)
    MainWindow._on_mode_change(window)
    assert window._mode_var.get() == erase_ui.MODE_ERASE
    assert events[-1] == ("erase", "activate")
