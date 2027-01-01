"""Contrats GUI de la ligne « Cette machine » du panneau Metashape."""

from __future__ import annotations

import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QSizePolicy

from gui.metashape_panel import MetashapePanel
from gui.worker_runner import WorkerTask
from services import machine_info, metashape_launcher
from tests.conftest import FakeExifToolClient
from tests.factories import make_photo, make_report
from tests.gui.main_window_helpers import _install_complete_report

# Méthodes réelles capturées à l'import du module (avant les monkeypatch de conftest).
REAL_PRELOAD = MetashapePanel.preload_machine_info
REAL_REFRESH = MetashapePanel.refresh_machine_info


def _base_info(disk_path: Path | None = None, **kwargs: Any) -> machine_info.MachineInfo:
    params: dict[str, Any] = {
        "cpu_name": "Intel Core i9-13900K",
        "cpu_name_raw": "13th Gen Intel(R) Core(TM) i9-13900K",
        "physical_cores": 24,
        "logical_threads": 32,
        "ram_total_bytes": 64 * 1024**3,
        "ram_available_bytes": 40 * 1024**3,
        "os_label": "Windows 11 64 bits",
        "gpus": (machine_info.GpuInfo("NVIDIA GeForce RTX 4090", memory_bytes=24 * 1024**3),),
        "gpu_source": "os",
        "disk_free_bytes": 512 * 1024**3,
        "disk_total_bytes": 1024**4,
        "disk_anchor": machine_info.disk_anchor_for(disk_path),
        "temp_free_bytes": 100 * 1024**3,
    }
    params.update(kwargs)
    return machine_info.MachineInfo(**params)


def _wait_until(qt_app: Any, predicate: Any, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qt_app.processEvents()
    return bool(predicate())


def test_machine_info_initial_widgets_and_grid_positions(make_main_window) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.metashape_panel
    assert panel.machine_info_label.text() == "Cette machine : lecture des informations…"
    assert panel.machine_info_label.wordWrap() is True
    assert panel.machine_info_refresh_button.text() == "Actualiser"
    assert panel.machine_info_refresh_button.isEnabled() is True
    assert panel.machine_info_refresh_button.toolTip()

    layout = panel.layout()
    assert layout is not None
    def row_of(widget: Any) -> int:
        idx = layout.indexOf(widget)
        assert idx >= 0
        return layout.getItemPosition(idx)[0]

    assert row_of(panel.metashape_status_label) == 0
    assert row_of(panel.metashape_project_label) == 1
    assert row_of(panel.create_psx_button) == 2
    assert row_of(panel.open_psx_button) == 2
    assert row_of(panel.machine_info_row) == 3
    assert row_of(panel.metashape_activity_row) == 4
    assert row_of(panel.metashape_log_label) == 5
    assert row_of(panel.metashape_alert_label) == 6

    # refresh_buttons() ne réécrit pas le libellé machine (aucun clignotement).
    before = panel.machine_info_label.text()
    panel.refresh_buttons()
    assert panel.machine_info_label.text() == before


def test_machine_info_slots_stale_generation_and_metashape_merge(
    make_main_window,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.metashape_panel

    panel._machine_request_id = 10
    panel._machine_stage2_pending = True
    base = _base_info()
    panel._on_machine_stage1(base, 10)
    assert panel.machine_info_label.text() == machine_info.format_machine_summary(base)
    assert "Metashape" in panel.machine_info_refresh_button.toolTip()
    assert panel.machine_info_refresh_button.isEnabled() is True

    # Résultat d'une génération périmée : ignoré.
    stale_snap = machine_info.MetashapeGpuSnapshot(
        gpus=(machine_info.GpuInfo("VIEILLE GPU"),), gpu_mask=1
    )
    panel._on_machine_metashape_ready(stale_snap, 9)
    assert "VIEILLE GPU" not in panel.machine_info_label.text()
    assert panel._machine_stage2_pending is True

    # Bonne génération : remplace les GPU Windows par ceux de Metashape.
    snap = machine_info.MetashapeGpuSnapshot(
        gpus=(
            machine_info.GpuInfo(
                "NVIDIA RTX A6000", memory_bytes=48 * 1024**3, enabled=True
            ),
        ),
        gpu_mask=1,
        cpu_enable=False,
    )
    panel._on_machine_metashape_ready(snap, 10)
    text = panel.machine_info_label.text()
    assert "NVIDIA RTX A6000" in text and "active" in text
    assert "vus par Windows" not in text
    assert panel._machine_stage2_pending is False
    assert panel.machine_info_refresh_button.isEnabled() is True
    assert "gpu_mask" in panel.machine_info_label.toolTip()
    assert win.coordinator.active_task is WorkerTask.IDLE
    assert not win.coordinator.is_busy

    # Ni refresh_buttons() ni reset() n'effacent les infos machine en cache.
    panel.refresh_buttons()
    assert panel.machine_info_label.text() == text
    panel.reset()
    assert panel.machine_info_label.text() == text
    assert panel._machine_info is not None


@pytest.mark.parametrize(
    ("width", "height"),
    [(1280, 768), (1366, 768), (1280, 720), (1240, 720)],
)
def test_machine_info_no_horizontal_overflow_on_common_screens(
    make_main_window, dataset_dir: Path, qt_app: Any, width: int, height: int
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    panel = win.metashape_panel

    long_base = _base_info(
        cpu_name="AMD Ryzen Threadripper PRO 7995WX",
        physical_cores=96,
        logical_threads=192,
        gpus=(
            machine_info.GpuInfo("NVIDIA GeForce RTX 4090 SUPER OC", memory_bytes=24 * 1024**3),
            machine_info.GpuInfo("AMD Radeon PRO W7800 32GB Edition", memory_bytes=32 * 1024**3),
        ),
    )
    panel._machine_request_id += 1
    panel._on_machine_stage1(long_base, panel._machine_request_id)

    win.resize(width, height)
    win.show()
    win.go_to_space(2)
    for _ in range(8):
        qt_app.processEvents()

    scroll = win.preparation_scroll
    viewport = scroll.viewport()
    assert scroll.horizontalScrollBar().maximum() == 0
    assert win.preparation_content.width() <= viewport.width()
    assert panel.width() <= viewport.width()
    assert panel.machine_info_label.width() >= 20
    assert panel.machine_info_label.height() >= panel.machine_info_label.heightForWidth(
        panel.machine_info_label.width()
    )
    btn_right = panel.machine_info_refresh_button.mapTo(
        viewport, panel.machine_info_refresh_button.rect().topRight()
    ).x()
    assert btn_right <= viewport.width()
    assert panel.machine_info_label.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
    win.close()


def test_machine_info_narrower_than_preparation_panel_minimum(
    make_main_window, dataset_dir: Path, qt_app: Any
) -> None:
    """Sous le minimum préexistant de PreparationPanel (~1181 px), notre rangée ne s'élargit pas."""
    win = make_main_window(exiftool_client=FakeExifToolClient())
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._machine_request_id += 1
    panel._on_machine_stage1(_base_info(), panel._machine_request_id)

    win.resize(1100, 700)
    win.show()
    win.go_to_space(2)
    for _ in range(8):
        qt_app.processEvents()

    assert (
        panel.machine_info_row.minimumSizeHint().width()
        < win.preparation_panel.minimumSizeHint().width()
    )
    label = panel.machine_info_label
    assert label.width() <= panel.machine_info_row.width()
    assert label.height() >= label.heightForWidth(label.width())
    win.close()


def test_auto_preload_on_startup_and_metashape_only_on_first_space3_view(
    make_main_window, dataset_dir: Path, qt_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    # Posés après make_main_window (dont la fixture pose ses propres no-op à la création),
    # et avant processEvents() pour intercepter le QTimer.singleShot(0) du constructeur.
    preload_calls: list[str] = []
    refresh_calls: list[bool] = []
    monkeypatch.setattr(
        MetashapePanel, "preload_machine_info", lambda self: preload_calls.append("preload")
    )
    monkeypatch.setattr(
        MetashapePanel,
        "refresh_machine_info",
        lambda self, *, include_metashape=True: refresh_calls.append(include_metashape),
    )

    qt_app.processEvents()
    assert "preload" in preload_calls
    # Pas de lancement de metashape.exe -r à l'ouverture de l'application.
    assert refresh_calls == []

    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    win.resize(1280, 800)
    win.show()
    win.go_to_space(2)
    for _ in range(5):
        qt_app.processEvents()

    assert refresh_calls == [True]
    assert win.metashape_panel.isVisible()

    # Aller-retour sur l'espace 3 : le cache de session évite toute nouvelle sonde auto.
    win.go_to_space(0)
    for _ in range(3):
        qt_app.processEvents()
    win.go_to_space(2)
    for _ in range(3):
        qt_app.processEvents()
    assert refresh_calls == [True]

    # Le clic sur « Actualiser » relance bien une lecture à la demande.
    win.metashape_panel.machine_info_refresh_button.click()
    assert refresh_calls == [True, True]


def test_real_background_threads_update_ui_without_worker_or_blocking(
    make_main_window,
    dataset_dir: Path,
    qt_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_base(disk_path: Path | None = None) -> machine_info.MachineInfo:
        time.sleep(0.02)
        return _base_info(disk_path)

    def fake_ms(executable: Path | None, **_kw: Any) -> machine_info.MetashapeGpuSnapshot:
        time.sleep(0.05)
        return machine_info.MetashapeGpuSnapshot(
            gpus=(
                machine_info.GpuInfo(
                    "MS RTX 5090", memory_bytes=32 * 1024**3, enabled=True
                ),
            ),
            gpu_mask=1,
            cpu_enable=True,
        )

    monkeypatch.setattr(machine_info, "collect_base_info", fake_base)
    monkeypatch.setattr(machine_info, "collect_metashape_gpus", fake_ms)

    win = make_main_window(exiftool_client=FakeExifToolClient())
    monkeypatch.setattr(MetashapePanel, "preload_machine_info", REAL_PRELOAD)
    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._executable = Path("metashape.exe")

    t0 = time.monotonic()
    panel.refresh_machine_info(include_metashape=True)
    immediate_dt = time.monotonic() - t0
    assert immediate_dt < 0.5  # retour immédiat sur le thread UI

    ok = _wait_until(
        qt_app,
        lambda: "MS RTX 5090" in panel.machine_info_label.text()
        and not panel._machine_stage2_pending
        and panel.machine_info_refresh_button.isEnabled(),
        timeout_s=4.0,
    )
    assert ok
    assert panel._machine_info is not None and panel._machine_info.gpu_source == "metashape"
    assert win.coordinator.active_task is WorkerTask.IDLE
    assert not win.coordinator.is_busy
    win.close()


def test_metashape_stage_skipped_when_worker_busy(
    make_main_window,
    dataset_dir: Path,
    qt_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_info, "collect_base_info", lambda disk_path=None: _base_info(disk_path))
    called: list[Any] = []
    monkeypatch.setattr(
        machine_info, "collect_metashape_gpus", lambda *a, **kw: called.append(a)
    )

    win = make_main_window(exiftool_client=FakeExifToolClient())
    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)
    monkeypatch.setattr(MetashapePanel, "preload_machine_info", REAL_PRELOAD)
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._executable = Path("metashape.exe")
    monkeypatch.setattr(win.coordinator, "is_thread_running", lambda: True)

    panel.refresh_machine_info(include_metashape=True)
    ok = _wait_until(
        qt_app,
        lambda: (
            panel._machine_info is not None
            and panel.machine_info_refresh_button.isEnabled()
            and "Une opération est en cours" in panel.machine_info_label.toolTip()
        ),
        timeout_s=4.0,
    )
    assert ok and called == []
    # Le label visible montre les GPU Windows, jamais une prétendue vue Metashape.
    assert "vus par Windows" in panel.machine_info_label.text()
    win.close()


class _RecordingProbeProc:
    """Processus de sonde factice dont l'arrêt précède tout lancement Metashape."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self._dead = False
        self.terminated_count = 0

    def poll(self) -> int | None:
        return 0 if self._dead else None

    def terminate(self) -> None:
        self.terminated_count += 1
        self.events.append("terminate")
        self._dead = True

    def kill(self) -> None:
        self.events.append("kill")
        self._dead = True

    def wait(self, timeout: float | None = None) -> int:
        self._dead = True
        return 0


@pytest.mark.parametrize("action", ["create", "open", "direct", "stop_poll"])
def test_probe_is_killed_before_any_metashape_launch_and_on_close(
    action: str,
    make_main_window,
    dataset_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._executable = Path("metashape.exe")
    monkeypatch.setattr(metashape_launcher, "has_exploitable_preparation", lambda *_a, **_kw: True)
    monkeypatch.setattr(metashape_launcher, "is_project_open", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        metashape_launcher, "find_project", lambda source, name: source / f"{name}.psx"
    )

    events: list[str] = []
    proc = _RecordingProbeProc(events)
    ev = threading.Event()
    with panel._probe_lock:
        panel._probe_popen = proc  # type: ignore[assignment]
        panel._probe_cancel_event = ev
    req_before = panel._machine_request_id

    def fake_start_worker(worker: Any) -> bool:
        events.append("start")
        return True

    monkeypatch.setattr(panel, "_start_metashape_worker", fake_start_worker)

    if action == "create":
        panel._metashape_create()
    elif action == "open":
        panel._metashape_open()
    elif action == "direct":
        assert panel.open_project_direct(dataset_dir / "direct.psx") is True
    else:
        panel.stop_poll()

    assert proc.terminated_count == 1
    assert ev.is_set() is True
    assert panel._machine_request_id > req_before
    assert panel._probe_popen is None and panel._probe_cancel_event is None
    if action == "stop_poll":
        assert events == ["terminate"]
    else:
        assert events[0] == "terminate" and "start" in events
        assert events.index("terminate") < events.index("start")


def test_probe_registration_race_and_emit_guards(make_main_window) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.metashape_panel

    events: list[str] = []
    stale_proc = _RecordingProbeProc(events)
    panel._machine_request_id = 50
    ev = threading.Event()
    ev.set()
    panel._register_probe_process(50, ev, stale_proc)  # type: ignore[arg-type]
    assert stale_proc.terminated_count == 1
    assert panel._probe_popen is None

    class _DeadSignal:
        def emit(self, *_args: Any) -> None:
            raise RuntimeError("Internal C++ object already deleted")

    assert (
        panel._emit_machine_signal(_DeadSignal(), threading.Event(), object(), 1) is False
    )
    cancelled_ev = threading.Event()
    cancelled_ev.set()

    class _CountingSignal:
        def __init__(self) -> None:
            self.count = 0

        def emit(self, *_args: Any) -> None:
            self.count += 1

    sig = _CountingSignal()
    assert panel._emit_machine_signal(sig, cancelled_ev, 1, 2) is False
    assert sig.count == 0


def test_start_thread_failure_restores_controls(
    make_main_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)
    panel = win.metashape_panel

    real_thread = threading.Thread

    class _SelectiveBrokenThread(real_thread):
        def start(self) -> None:
            if self.name and self.name.startswith("machine-info-"):
                raise RuntimeError("threads épuisés")
            super().start()

    monkeypatch.setattr("gui.metashape_panel.threading.Thread", _SelectiveBrokenThread)
    panel.refresh_machine_info(include_metashape=True)
    assert panel.machine_info_label.text() == (
        "Cette machine : collecte en arrière-plan indisponible"
    )
    assert panel.machine_info_refresh_button.isEnabled() is True
    assert panel._machine_stage2_pending is False


def test_register_probe_process_keeps_current_live_process(make_main_window) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.metashape_panel
    events: list[str] = []
    proc = _RecordingProbeProc(events)
    ev = threading.Event()
    panel._machine_request_id = 7
    panel._register_probe_process(7, ev, proc)  # type: ignore[arg-type]
    assert panel._probe_popen is proc
    assert proc.terminated_count == 0
    panel.cancel_machine_probe(wait=True)
    assert proc.terminated_count == 1


def test_disk_anchor_change_triggers_base_preload_not_metashape(
    make_main_window, dataset_dir: Path, tmp_path: Path
) -> None:
    del tmp_path
    win = make_main_window(exiftool_client=FakeExifToolClient())
    report = make_report(source_path=dataset_dir, photos=(make_photo("a.jpg"),))
    _install_complete_report(win, report)
    panel = win.metashape_panel
    panel._machine_info = _base_info()
    panel._machine_disk_anchor = "Q:\\"
    panel._machine_stage2_pending = False

    preloads: list[str] = []
    panel.preload_machine_info = lambda: preloads.append("ok")  # type: ignore[method-assign]
    panel._sync_machine_disk_anchor()
    assert preloads == ["ok"]
    assert panel._machine_disk_anchor == machine_info.disk_anchor_for(Path(dataset_dir))

    # Tant qu'une sonde Metashape est en cours, pas de préchargement concurrent.
    panel._machine_disk_anchor = "Q:\\"
    panel._machine_stage2_pending = True
    panel._sync_machine_disk_anchor()
    assert preloads == ["ok"]


DEFAULT_REFRESH_TOOLTIP = (
    "Relire les informations de cette machine et la configuration GPU de Metashape."
)


def test_cancel_machine_probe_restores_refresh_button_idle(
    make_main_window, qt_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    qt_app.processEvents()
    panel = win.metashape_panel
    panel.machine_info_refresh_button.setEnabled(False)
    panel.machine_info_refresh_button.setToolTip(
        "Lecture des informations de cette machine en cours…"
    )
    panel._machine_stage2_pending = True
    ev = threading.Event()
    with panel._probe_lock:
        panel._probe_cancel_event = ev
    panel.cancel_machine_probe(wait=True)
    assert panel.machine_info_refresh_button.isEnabled() is True
    assert panel.machine_info_refresh_button.toolTip() == DEFAULT_REFRESH_TOOLTIP
    assert panel._machine_stage2_pending is False
    assert ev.is_set() is True

    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)
    monkeypatch.setattr(MetashapePanel, "preload_machine_info", REAL_PRELOAD)
    entered = threading.Event()
    release = threading.Event()

    def slow_base(disk_path: Path | None = None) -> machine_info.MachineInfo:
        entered.set()
        release.wait(3.0)
        return _base_info(disk_path)

    called_ms: list[Any] = []
    monkeypatch.setattr(machine_info, "collect_base_info", slow_base)
    monkeypatch.setattr(
        machine_info,
        "collect_metashape_gpus",
        lambda *args, **kwargs: called_ms.append(args),
    )
    panel._executable = Path("metashape.exe")
    try:
        panel.refresh_machine_info(include_metashape=True)
        assert entered.wait(2.0)
        assert panel._machine_stage2_pending is True
        assert panel.machine_info_refresh_button.isEnabled() is False
        panel.cancel_machine_probe(wait=True)
        assert panel.machine_info_refresh_button.isEnabled() is True
        assert panel.machine_info_refresh_button.toolTip() == DEFAULT_REFRESH_TOOLTIP
        assert panel._machine_stage2_pending is False
    finally:
        release.set()
    for _ in range(20):
        qt_app.processEvents()
        time.sleep(0.005)
    assert panel._machine_info is None
    assert called_ms == []
    assert panel.machine_info_refresh_button.isEnabled() is True
    assert panel.machine_info_label.text() == "Cette machine : lecture des informations…"
    win.close()


def test_spawn_lock_closes_popen_cancel_race(
    make_main_window, qt_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _RaceProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.terminated = 0
            self.killed = 0
            self.stdout = types.SimpleNamespace(close=lambda: None)

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated += 1
            self.returncode = -15

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            if self.returncode is None:
                self.returncode = -15
            return self.returncode

        def communicate(self, timeout: float | None = None) -> Any:
            return "ok", None

    proc = _RaceProc()

    def slow_popen(command: list[str], **kwargs: Any) -> _RaceProc:
        time.sleep(0.5)
        return proc

    monkeypatch.setattr(machine_info.subprocess, "Popen", slow_popen)
    ev = threading.Event()
    timer = threading.Timer(0.2, ev.set)
    timer.start()
    try:
        res = machine_info._run_probe_headless(
            Path("metashape.exe"),
            Path("s.py"),
            5.0,
            cancel_event=ev,
            spawn_lock=threading.Lock(),
        )
    finally:
        timer.cancel()
    assert res.cancelled is True
    assert proc.terminated == 1
    assert proc.poll() is not None

    win = make_main_window(exiftool_client=FakeExifToolClient())
    qt_app.processEvents()
    panel = win.metashape_panel

    class _LingeringProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.terminated = 0
            self.killed = 0

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = -15
            return -15

    late = _LingeringProc()
    orphan = _LingeringProc()
    cancel_ev = threading.Event()
    with panel._probe_lock:
        panel._probe_popen = late  # type: ignore[assignment]
        panel._orphan_procs.append(orphan)  # type: ignore[arg-type]
        panel._probe_cancel_event = cancel_ev
    panel.cancel_machine_probe(wait=True)
    assert cancel_ev.is_set() is True
    assert late.terminated == 1 and orphan.terminated == 1
    assert late.poll() is not None and orphan.poll() is not None
    assert panel._probe_popen is None
    assert panel._orphan_procs == []
    win.close()


def test_consecutive_refreshes_do_not_overlap_metashape_stage2(
    make_main_window, qt_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    qt_app.processEvents()
    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)
    monkeypatch.setattr(
        machine_info,
        "collect_base_info",
        lambda disk_path=None: _base_info(disk_path),
    )
    panel = win.metashape_panel
    panel._executable = Path("metashape.exe")
    first_started = threading.Event()
    timestamps: dict[str, float] = {}
    calls: list[Any] = []

    def fake_ms(executable: Path | None, **kwargs: Any) -> machine_info.MetashapeGpuSnapshot:
        calls.append(executable)
        cancel_event = kwargs.get("cancel_event")
        if len(calls) == 1:
            first_started.set()
            if cancel_event is not None:
                cancel_event.wait(3.0)
            time.sleep(0.25)
            timestamps["exit"] = time.monotonic()
            return machine_info.MetashapeGpuSnapshot(cancelled=True)
        timestamps["start2"] = time.monotonic()
        return machine_info.MetashapeGpuSnapshot(
            gpus=(machine_info.GpuInfo("SECONDE", enabled=True),),
            gpu_mask=1,
            cpu_enable=False,
        )

    monkeypatch.setattr(machine_info, "collect_metashape_gpus", fake_ms)
    panel.refresh_machine_info(include_metashape=True)
    assert first_started.wait(2.0)
    panel.refresh_machine_info(include_metashape=True)
    ok = _wait_until(
        qt_app,
        lambda: "SECONDE" in panel.machine_info_label.text()
        and not panel._machine_stage2_pending
        and panel.machine_info_refresh_button.isEnabled(),
        timeout_s=5.0,
    )
    assert ok
    assert len(calls) == 2
    assert timestamps["start2"] >= timestamps["exit"]
    win.close()


def test_disk_anchor_change_preserves_metashape_gpus_and_does_not_swallow_anchor(
    make_main_window,
    dataset_dir: Path,
    qt_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    qt_app.processEvents()
    panel = win.metashape_panel
    monkeypatch.setattr(panel, "_dataset_disk_path", lambda: Path("D:/photos"))
    monkeypatch.setattr(
        machine_info,
        "disk_anchor_for",
        lambda path: "D:\\" if str(path).startswith("D") else "C:\\",
    )
    gpu_ms = machine_info.GpuInfo(
        "METASHAPE RTX", memory_bytes=24 * 1024**3, enabled=True
    )
    panel._machine_info = _base_info(
        disk_path=dataset_dir,
        disk_anchor="C:\\",
        gpu_source="metashape",
        gpus=(gpu_ms,),
        gpu_mask=1,
        cpu_enable=True,
    )
    panel._machine_disk_anchor = "C:\\"
    panel._machine_stage2_pending = True
    panel._sync_machine_disk_anchor()
    assert panel._machine_disk_anchor == "C:\\"

    panel._machine_stage2_pending = False
    monkeypatch.setattr(MetashapePanel, "preload_machine_info", REAL_PRELOAD)
    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)

    def base_d(disk_path: Path | None = None) -> machine_info.MachineInfo:
        return _base_info(
            disk_path,
            disk_free_bytes=5 * 1024**3,
            disk_anchor="D:\\",
            gpus=(machine_info.GpuInfo("OS GPU"),),
            gpu_source="os",
        )

    monkeypatch.setattr(machine_info, "collect_base_info", base_d)
    monkeypatch.setattr(
        machine_info,
        "collect_metashape_gpus",
        lambda *args, **kwargs: pytest.fail("sonde Metashape inattendue"),
    )
    panel._sync_machine_disk_anchor()
    ok = _wait_until(
        qt_app,
        lambda: panel._machine_disk_anchor == "D:\\"
        and "Disque libre 5" in panel.machine_info_label.text(),
        timeout_s=4.0,
    )
    assert ok
    assert panel._machine_info is not None
    assert panel._machine_info.gpu_source == "metashape"
    assert panel._machine_info.disk_anchor == "D:\\"
    assert "METASHAPE RTX" in panel.machine_info_label.text()
    assert "OS GPU" not in panel.machine_info_label.text()
    win.close()


def test_stage2_skipped_without_metashape_executable_even_when_worker_busy(
    make_main_window, qt_app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    qt_app.processEvents()
    monkeypatch.setattr(MetashapePanel, "refresh_machine_info", REAL_REFRESH)
    monkeypatch.setattr(MetashapePanel, "preload_machine_info", REAL_PRELOAD)
    panel = win.metashape_panel
    panel._executable = None
    monkeypatch.setattr(win.coordinator, "is_thread_running", lambda: True)
    monkeypatch.setattr(
        machine_info,
        "collect_base_info",
        lambda disk_path=None: _base_info(disk_path),
    )
    called: list[Any] = []

    def fake_ms(*args: Any, **kwargs: Any) -> machine_info.MetashapeGpuSnapshot:
        called.append(args)
        return machine_info.MetashapeGpuSnapshot(
            error_note="ne doit pas être appelé"
        )

    monkeypatch.setattr(machine_info, "collect_metashape_gpus", fake_ms)
    panel.refresh_machine_info(include_metashape=True)
    ok = _wait_until(
        qt_app,
        lambda: panel._machine_info is not None
        and panel.machine_info_refresh_button.isEnabled()
        and not panel._machine_stage2_pending,
        timeout_s=4.0,
    )
    assert ok
    assert called == []
    assert panel.machine_info_refresh_button.toolTip() == DEFAULT_REFRESH_TOOLTIP
    assert "Une opération est en cours" not in panel.machine_info_label.toolTip()
    win.close()


def test_on_metashape_settings_changed_rearms_and_refreshes(
    make_main_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_main_window(exiftool_client=FakeExifToolClient())
    panel = win.metashape_panel
    panel._machine_metashape_attempted = True
    calls: list[bool] = []

    def spy(*, include_metashape: bool = True) -> None:
        calls.append(include_metashape)

    monkeypatch.setattr(panel, "refresh_machine_info", spy)
    monkeypatch.setattr(panel, "isVisible", lambda: False)
    panel.on_metashape_settings_changed()
    assert panel._machine_metashape_attempted is False
    assert calls == []

    panel._machine_metashape_attempted = True
    monkeypatch.setattr(panel, "isVisible", lambda: True)
    panel.on_metashape_settings_changed()
    assert panel._machine_metashape_attempted is False
    assert calls == [True]
    win.close()
