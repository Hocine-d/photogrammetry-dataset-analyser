"""Déterminisme de bout en bout du moteur entre exécution séquentielle et parallèle."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.analysis_engine import AnalysisEngine
from readers.exiftool_client import find_exiftool

_FIXED_DT = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


def _plain(report: Any) -> Any:
    """Projection métier comparable (ignore config propre à chaque run, horodatage et estimation de coût liée aux workers)."""
    read_check_biz = (
        replace(
            report.read_check,
            estimated_full_seconds=0.0,
        )
        if report.read_check is not None
        else None
    )
    return replace(
        report,
        generated_at=_FIXED_DT,
        analysis_config={},
        read_check=read_check_biz,
    )


@pytest.mark.skipif(find_exiftool() is None, reason="ExifTool embarqué absent")
def test_engine_report_is_identical_serial_vs_parallel_transports(
    tmp_path: Path,
    default_cfg: dict[str, Any],
    make_jpeg,
) -> None:
    dataset = tmp_path / "rich_dataset"
    dataset.mkdir()

    # JPEG variés : appareils, focales, ISO, flash, dates, GPS et orientation.
    for i in range(24):
        make_jpeg(
            f"DJI_{i:03d}.JPG" if i % 3 else f"IMG_{i:03d}.jpg",
            size=(120 + (i % 4) * 16, 80 + (i % 3) * 16),
            color=(20 * (i % 10), 100, 150),
            folder=dataset,
            exif_tags={
                0x010F: "Canon" if i % 4 else "Sony",
                0x0110: "EOS R5" if i % 4 else "A7 IV",
                0x0112: (i % 8) + 1,
                0x8827: 100 * ((i % 5) + 1),
            },
        )
    # Doublons binaires exacts et fichiers de même taille à contenu différent.
    data = (dataset / "IMG_000.jpg").read_bytes()
    (dataset / "copie_de_IMG_000.jpg").write_bytes(data)
    (dataset / "copie_(1).jpg").write_bytes(data)
    same_size_other = b"\x00" * len(data)
    (dataset / "IMG_999.jpg").write_bytes(same_size_other)

    # Fichier corrompu illisible + faux RAW metadata-only valides/corrompus.
    (dataset / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe0broken-without-end")
    raw_bytes = b"II*\x00" + b"\x00" * 4096
    (dataset / "raw_01.cr2").write_bytes(raw_bytes)
    (dataset / "raw_02.cr2").write_bytes(raw_bytes)

    import copy

    from readers.exiftool_client import ExifToolClient

    def run_with(mutator) -> Any:
        cfg = copy.deepcopy(default_cfg)
        mutator(cfg)
        client = ExifToolClient.from_config(cfg)
        return AnalysisEngine(cfg, dataset, client=client).run()

    ref_serial_batch = run_with(
        lambda c: (
            c["analysis"].update({"max_workers": 1, "read_check_mode": "full"}),
            c["exiftool"].update({"read_transport": "batch", "read_workers": 1, "batch_size": 4}),
        )
    )
    ref_serial_stay_open = run_with(
        lambda c: (
            c["analysis"].update({"max_workers": 1, "read_check_mode": "full"}),
            c["exiftool"].update({"read_transport": "stay_open", "read_workers": 1, "read_chunk_size": 4}),
        )
    )
    parallel_auto = run_with(
        lambda c: (
            c["analysis"].update({"max_workers": None, "io_workers": None, "read_check_mode": "full"}),
            c["exiftool"].update({"read_transport": "stay_open", "read_workers": None, "read_chunk_size": 5}),
        )
    )
    parallel_mixed_transport = run_with(
        lambda c: (
            c["analysis"].update({"max_workers": 6, "io_workers": 8, "read_check_mode": "full"}),
            c["exiftool"].update({"read_transport": "batch", "batch_size": 3}),
        )
    )

    expected = _plain(ref_serial_batch)
    assert len(ref_serial_batch.photos) == 30
    assert ref_serial_batch.findings  # plusieurs règles déclenchées
    assert _plain(ref_serial_stay_open) == expected
    assert _plain(parallel_auto) == expected
    assert _plain(parallel_mixed_transport) == expected
