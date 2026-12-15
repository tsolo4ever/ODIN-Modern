"""UI safety gates for guarded erase; all targets and workers are synthetic."""

from __future__ import annotations

import sys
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

    answers = iter(["2", "wrong"])

    def answer(_title, prompt, **_kwargs):
        prompts.append(prompt)
        return next(answers)

    try:
        monkeypatch.setattr(erase_ui, "EraseWorker", FakeWorker)
        monkeypatch.setattr(erase_ui.simpledialog, "askstring", answer)
        panel._operator_var.set("Synthetic operator")
        panel._start_all()
        assert len(prompts) == 2
        assert "Disk 2" in prompts[0] and "Disk 3" in prompts[1]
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
