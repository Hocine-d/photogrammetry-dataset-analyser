"""Tests du pré-calcul de rapport hors thread UI (``gui/report_precompute.py``)."""

from __future__ import annotations

import ast
import gc
import logging
import weakref
from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

import core.models as models_module
from gui import gps_map_view as gps_map_module
from gui import report_precompute as precompute_module
from gui import results_view as results_view_module
from gui.gps_map_view import PhotoGpsMapView
from gui.gps_projection import project_photos as real_project_photos
from gui.report_precompute import (
    ReportPrecompute,
    clear_precompute_cache,
    compute_precompute,
    get_precompute,
)
from gui.results_view import DashboardWidget
from gui.workers import AnalysisWorker
from rules.profile import DEFAULT_FOCAL_ROUNDING_MM
from rules.profile import build_groups as real_build_groups
from tests.factories import make_finding, make_gps, make_photo, make_report


@pytest.fixture(autouse=True)
def _isolate_precompute_cache() -> Iterator[None]:
    clear_precompute_cache()
    yield
    clear_precompute_cache()


@pytest.fixture
def widget_factory(qt_app) -> Iterator[Callable[[Any], Any]]:
    """Instancie des widgets Qt et garantit leur destruction en fin de test."""
    created: list[Any] = []

    def _make(widget_cls: Any) -> Any:
        widget = widget_cls()
        created.append(widget)
        return widget

    yield _make

    for widget in reversed(created):
        widget.close()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qt_app.processEvents()


def _gps_report():
    photos = tuple(
        make_photo(
            f"IMG_{index:02d}.jpg",
            gps=make_gps(
                latitude=48.8566 + index * 0.001,
                longitude=2.3522 + index * 0.001,
            ),
            focal_length_mm=24.0 + index * 10.0,
        )
        for index in range(3)
    )
    findings = (make_finding("rule_gps", affected=("IMG_00.jpg",)),)
    return make_report(photos=photos, findings=findings)


def test_module_is_qt_free_and_report_precompute_is_frozen() -> None:
    module_file = Path(precompute_module.__file__)
    tree = ast.parse(module_file.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] != "PySide6" for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] != "PySide6"

    assert ReportPrecompute.__dataclass_params__.frozen is True
    assert "__slots__" in ReportPrecompute.__dict__

    bundle = compute_precompute(_gps_report())
    with pytest.raises(FrozenInstanceError):
        bundle.photo_count = 0  # type: ignore[misc]
    with pytest.raises(TypeError):
        bundle.groups_all["format"] = ()  # type: ignore[index]


def test_precompute_cache_identity_isolation_and_clear() -> None:
    report_a = make_report(photos=(make_photo("a.jpg"),))
    report_b = make_report(photos=(make_photo("b.jpg"), make_photo("c.jpg")))

    assert get_precompute(report_a) is None
    bundle_a = compute_precompute(report_a)
    assert get_precompute(report_a) is bundle_a
    assert get_precompute(report_b) is None
    assert bundle_a.photo_count == 1
    assert bundle_a.groups_all == real_build_groups(
        report_a.photos, DEFAULT_FOCAL_ROUNDING_MM
    )
    assert bundle_a.base_projection == real_project_photos(report_a.photos)

    bundle_b = compute_precompute(report_b)
    assert bundle_b is not bundle_a
    assert bundle_b.photo_count == 2
    assert get_precompute(report_a) is bundle_a
    assert get_precompute(report_b) is bundle_b

    clear_precompute_cache()
    assert get_precompute(report_a) is None
    assert get_precompute(report_b) is None


def test_precompute_cache_does_not_retain_report_and_evicts_on_gc() -> None:
    report = _gps_report()
    report_ref = weakref.ref(report)
    report_id = id(report)

    compute_precompute(report)
    assert report_id in precompute_module._PRECOMPUTE_CACHE

    del report
    gc.collect()

    assert report_ref() is None
    assert report_id not in precompute_module._PRECOMPUTE_CACHE


def test_compute_precompute_uses_report_focal_rounding() -> None:
    report = make_report(
        photos=(make_photo("a.jpg", focal_length_mm=24.0),),
        analysis_config={"analysis": {"focal_group_rounding_mm": 0.5}},
    )
    bundle = compute_precompute(report)
    assert bundle.groups_all == real_build_groups(report.photos, 0.5)

    default_report = make_report(photos=(make_photo("a.jpg"),), analysis_config={})
    default_bundle = compute_precompute(default_report)
    assert default_bundle.groups_all == real_build_groups(
        default_report.photos, DEFAULT_FOCAL_ROUNDING_MM
    )


def test_warm_caches_prepopulates_findings_index_idempotently() -> None:
    photos = (make_photo("a.jpg"), make_photo("b.jpg"), make_photo("c.jpg"))
    f1 = make_finding("rule_1", affected=("a.jpg", "b.jpg"))
    f2 = make_finding("rule_2", affected=("b.jpg",))
    report = make_report(photos=photos, findings=(f1, f2))

    models_module._FINDINGS_INDEX_CACHE.pop(id(report), None)
    report.warm_caches()

    entry = models_module._FINDINGS_INDEX_CACHE.get(id(report))
    assert entry is not None and entry[0]() is report

    assert report.findings_for("a.jpg") == (f1,)
    assert report.findings_for("b.jpg") == (f1, f2)
    assert report.findings_for("c.jpg") == ()
    assert report.findings_for("absent.jpg") == ()

    report.warm_caches()
    assert models_module._FINDINGS_INDEX_CACHE[id(report)][1] is entry[1]
    assert report.findings == (f1, f2)
    assert report.photos == photos

    with pytest.raises(FrozenInstanceError):
        report.is_partial = True  # type: ignore[misc]


def test_gps_map_set_report_uses_precomputed_projection(
    qt_app, widget_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    report = _gps_report()
    view = widget_factory(PhotoGpsMapView)
    bundle = compute_precompute(report)

    def forbidden_project(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("project_photos rappelé malgré le pré-calcul")

    monkeypatch.setattr(gps_map_module, "project_photos", forbidden_project)
    view.set_report(report)

    assert view._base_projection is bundle.base_projection
    assert view._base_projection == real_project_photos(report.photos)


def test_gps_map_set_report_fallback_without_precompute(
    qt_app, widget_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    report = _gps_report()
    view = widget_factory(PhotoGpsMapView)
    calls: list[Any] = []

    def spy_project(photos: Any, **kwargs: Any) -> Any:
        calls.append(photos)
        return real_project_photos(photos, **kwargs)

    monkeypatch.setattr(gps_map_module, "project_photos", spy_project)
    view.set_report(report)

    assert calls == [report.photos]
    assert view._base_projection == real_project_photos(report.photos)


def test_dashboard_update_report_uses_precomputed_groups(
    qt_app, widget_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    report = _gps_report()
    reference = widget_factory(DashboardWidget)
    reference.update_report(report)
    expected_texts = {
        key: label.text() for key, label in reference.labels.items()
    }

    compute_precompute(report)

    def forbidden_groups(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("build_groups rappelé malgré le pré-calcul")

    monkeypatch.setattr(results_view_module, "build_groups", forbidden_groups)
    dashboard = widget_factory(DashboardWidget)
    dashboard.update_report(report)

    assert {
        key: label.text() for key, label in dashboard.labels.items()
    } == expected_texts


def test_dashboard_update_report_fallback_without_precompute(
    qt_app, widget_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    report = _gps_report()
    dashboard = widget_factory(DashboardWidget)
    calls: list[Any] = []

    def spy_groups(photos: Any, rounding: Any) -> Any:
        calls.append((photos, rounding))
        return real_build_groups(photos, rounding)

    monkeypatch.setattr(results_view_module, "build_groups", spy_groups)
    dashboard.update_report(report)

    assert len(calls) == 1
    assert calls[0][0] == report.photos


def test_analysis_worker_precomputes_before_finished_signal(
    qt_app, default_cfg: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    report = _gps_report()
    worker = AnalysisWorker(default_cfg, tmp_path)

    def fake_run(*, callbacks: Any = None, cancel_check: Any = None) -> Any:
        del callbacks
        assert cancel_check is not None and cancel_check() is False
        return report

    monkeypatch.setattr(worker._engine, "run", fake_run)

    events: list[str] = []
    seen_bundles: list[ReportPrecompute | None] = []
    worker.error.connect(lambda msg: events.append(f"error:{msg}"))
    worker.cancelled.connect(lambda: events.append("cancelled"))
    worker.finished.connect(
        lambda r: (events.append("finished"), seen_bundles.append(get_precompute(r)))
    )

    worker.run()

    assert events == ["finished"]
    assert len(seen_bundles) == 1 and seen_bundles[0] is not None
    assert get_precompute(report) is seen_bundles[0]
    assert report.findings_for("IMG_00.jpg") == report.findings


def test_analysis_worker_precompute_failure_still_finishes(
    qt_app,
    default_cfg: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    del qt_app
    report = _gps_report()
    worker = AnalysisWorker(default_cfg, tmp_path)
    monkeypatch.setattr(worker._engine, "run", lambda **_kwargs: report)

    def broken_precompute(_report: Any) -> Any:
        raise RuntimeError("pré-calcul en échec")

    monkeypatch.setattr(
        precompute_module, "compute_precompute", broken_precompute
    )

    errors: list[str] = []
    finished: list[Any] = []
    worker.error.connect(errors.append)
    worker.finished.connect(finished.append)

    with caplog.at_level(logging.WARNING, logger="gui.workers"):
        worker.run()

    assert errors == []
    assert finished == [report]
    assert get_precompute(report) is None
    assert "Pré-calcul du rapport ignoré" in caplog.text


def test_analysis_worker_ignores_non_dataset_report_double(
    qt_app, default_cfg: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    double = SimpleNamespace(is_partial=False, marker="double")
    worker = AnalysisWorker(default_cfg, tmp_path)
    monkeypatch.setattr(worker._engine, "run", lambda **_kwargs: double)

    finished: list[Any] = []
    worker.finished.connect(finished.append)
    worker.run()

    assert finished == [double]
