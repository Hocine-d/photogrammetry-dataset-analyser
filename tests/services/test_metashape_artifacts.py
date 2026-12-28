"""Tests Metashape — artefacts d'import, mapping, plan et ``images.txt``.

Distinction API publique / helpers internes :
- API publique : ``load_dataset_name``, ``has_exploitable_preparation``,
  ``build_images_list`` et ``write_import_artifacts`` ;
- helpers internes : lignes exploitables et plan (``_preparation_exploitable_rows``,
  ``_load_plan_lookup``, ``_verify_entry_identity``), résumé d'import
  (``_parse_import_summary``, ``_split_summary_marker``,
  ``_format_ignored_extensions``) et nettoyage (``_cleanup_import_artifacts``).
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import sys
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from config.defaults import default_config
from core.exceptions import PreparationRefusedError
from readers.file_fingerprint import compute_integrity_fingerprint, compute_sha256_full
from services import metashape_launcher
from services.dataset_preparer import MAPPING_FILENAME, PLAN_FILENAME
from services.metashape_launcher import (
    IMAGES_LIST_NAME,
    IMPORT_SCRIPT_NAME,
    ImportArtifacts,
    _cleanup_import_artifacts,
    _format_ignored_extensions,
    _load_plan_lookup,
    _parse_import_summary,
    _preparation_exploitable_rows,
    _split_summary_marker,
    _verify_entry_identity,
    build_images_list,
    has_exploitable_preparation,
    load_dataset_name,
    write_import_artifacts,
)

# reset_launched_registry est une fixture autouse : importée pour être découverte par pytest.
from tests.services.metashape_helpers import (
    mapping_row,
    mark_reparse_point,
    reset_launched_registry,  # noqa: F401
    write_mapping,
    write_plan,
)


class TestDatasetArtifacts:
    def test_load_dataset_name(self, tmp_path: Path) -> None:
        manifest = tmp_path / "_prep" / "preparation_manifest.json"
        assert load_dataset_name(tmp_path, default_config()) is None
        manifest.parent.mkdir()
        manifest.write_text(
            json.dumps({"dataset_name": "  Trip  "}), encoding="utf-8"
        )
        assert load_dataset_name(tmp_path, default_config()) == "Trip"
        for bad_payload in (
            json.dumps({"dataset_name": ""}),
            json.dumps({"dataset_name": 42}),
            json.dumps({"dataset_name": "CON"}),
            "[]",
            "{pas du json",
        ):
            manifest.write_text(bad_payload, encoding="utf-8")
            assert load_dataset_name(tmp_path, default_config()) is None

    def test_load_dataset_name_custom_prep_dir(self, tmp_path: Path) -> None:
        config = default_config()
        config["preparation"]["prep_dir"] = "travail"
        manifest = tmp_path / "travail" / "preparation_manifest.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"dataset_name": "Trip"}), encoding="utf-8")
        assert load_dataset_name(tmp_path, config) == "Trip"

    def test_exploitable_rows_filters_and_append_only(self, tmp_path: Path) -> None:
        write_mapping(
            tmp_path,
            [
                mapping_row("a.jpg"),
                mapping_row("b.jpg", result="skipped_already_done"),
                mapping_row("c.jpg", result="failed_io"),
                mapping_row("d.jpg", status="Rejected"),
            ],
        )
        rows = _preparation_exploitable_rows(tmp_path, default_config())
        assert [row["destination_relative_path"] for row in rows] == [
            "a.jpg",
            "b.jpg",
        ]
        assert has_exploitable_preparation(tmp_path, default_config()) is True

        # Journal en ajout seul : la dernière ligne d'une source l'emporte.
        write_mapping(
            tmp_path,
            [
                mapping_row("a.jpg", source="raw.jpg", status="Accepted", result="renamed"),
                mapping_row(
                    "_Rejected/raw.jpg", source="raw.jpg", status="Rejected", result="moved"
                ),
            ],
        )
        assert _preparation_exploitable_rows(tmp_path, default_config()) == []
        assert has_exploitable_preparation(tmp_path, default_config()) is False

        write_mapping(
            tmp_path,
            [
                mapping_row("a.jpg", source="raw.jpg", status="Accepted", result="failed_io"),
                mapping_row(
                    "raw.jpg",
                    source="raw.jpg",
                    status="Accepted",
                    result="skipped_already_done",
                ),
            ],
        )
        assert has_exploitable_preparation(tmp_path, default_config()) is True

    def test_exploitable_rows_missing_or_invalid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert _preparation_exploitable_rows(tmp_path, default_config()) == []
        assert has_exploitable_preparation(tmp_path, default_config()) is False
        prep = tmp_path / "_prep"
        prep.mkdir()
        (prep / MAPPING_FILENAME).write_text("a,b\n1,2\n", encoding="utf-8")
        with pytest.raises(PreparationRefusedError, match="en-tête inattendu"):
            _preparation_exploitable_rows(tmp_path, default_config())
        with pytest.raises(PreparationRefusedError, match="en-tête inattendu"):
            has_exploitable_preparation(tmp_path, default_config())

        monkeypatch.setattr(
            metashape_launcher,
            "read_mapping_rows",
            lambda _p: (_ for _ in ()).throw(PreparationRefusedError("corrompu")),
        )
        with pytest.raises(PreparationRefusedError, match="corrompu"):
            _preparation_exploitable_rows(tmp_path, default_config())
        with pytest.raises(PreparationRefusedError, match="corrompu"):
            has_exploitable_preparation(tmp_path, default_config())

    def test_load_plan_lookup(self, tmp_path: Path) -> None:
        assert _load_plan_lookup(tmp_path, default_config()) is None
        write_plan(
            tmp_path,
            [
                {
                    "status": "Accepted",
                    "source_relative_path": "a.jpg",
                    "source_size_bytes": 1,
                    "source_mtime_ns": 1,
                    "source_integrity_fingerprint": "fp-a",
                    "source_sha256_full": None,
                    "preflight_result": "ready",
                    "destination_relative_path": "a_01.jpg",
                },
                {
                    "status": "Accepted",
                    "source_relative_path": "b.jpg",
                    "source_size_bytes": 2,
                    "source_mtime_ns": 2,
                    "source_integrity_fingerprint": "fp-b",
                    "source_sha256_full": None,
                    "preflight_result": "ready",
                    "destination_relative_path": "b_01.jpg",
                },
            ],
        )
        loaded = _load_plan_lookup(tmp_path, default_config())
        assert loaded is not None
        mode, by_source = loaded
        assert mode == "partial"
        assert set(by_source) == {"a.jpg", "b.jpg"}

    def test_load_plan_lookup_validates_schema_mode_and_full_sha(
        self, tmp_path: Path
    ) -> None:
        valid_entry = {
            "status": "Accepted",
            "source_relative_path": "a.jpg",
            "source_size_bytes": 1,
            "source_mtime_ns": 1,
            "source_integrity_fingerprint": "fp-a",
            "source_sha256_full": "sha-a",
            "preflight_result": "ready",
            "destination_relative_path": "a_01.jpg",
        }
        for kwargs in (
            {"schema_version": 2},
            {"algorithm": "autre"},
            {"mode": "inconnu"},
            {"dataset_name": ""},
        ):
            write_plan(tmp_path, [valid_entry], **kwargs)
            assert _load_plan_lookup(tmp_path, default_config()) is None

        write_plan(
            tmp_path,
            [{**valid_entry, "source_sha256_full": None}],
            mode="full",
        )
        assert _load_plan_lookup(tmp_path, default_config()) is None

        write_plan(
            tmp_path,
            [{**valid_entry, "source_sha256_full": None}],
            mode="partial",
        )
        loaded = _load_plan_lookup(tmp_path, default_config())
        assert loaded is not None and loaded[0] == "partial"

        write_plan(tmp_path, ["bruit"], mode="partial")  # type: ignore[list-item]
        assert _load_plan_lookup(tmp_path, default_config()) is None

        # Les destinations de rejets imbriquées restent des chemins relatifs sûrs.
        rejected_entry = {
            **valid_entry,
            "status": "Rejected",
            "destination_relative_path": "_Rejected/a.jpg",
        }
        write_plan(tmp_path, [rejected_entry], mode="partial")
        loaded = _load_plan_lookup(tmp_path, default_config())
        assert loaded is not None and set(loaded[1]) == {"a.jpg"}

    def test_load_plan_lookup_does_not_compute_full_sha(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.jpg"
        path.write_bytes(b"contenu")
        stat = path.stat()
        entry = {
            "status": "Accepted",
            "source_relative_path": "a.jpg",
            "source_size_bytes": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
            "source_integrity_fingerprint": compute_integrity_fingerprint(path),
            "source_sha256_full": compute_sha256_full(path),
            "preflight_result": "ready",
            "destination_relative_path": "a.jpg",
        }
        write_plan(tmp_path, [entry], mode="full")
        monkeypatch.setattr(
            metashape_launcher,
            "compute_sha256_full",
            lambda _p: pytest.fail("SHA-256 complet calculé au chargement du plan"),
        )
        loaded = _load_plan_lookup(tmp_path, default_config())
        assert loaded is not None
        assert loaded[0] == "full"

    def test_load_plan_lookup_invalid_json(self, tmp_path: Path) -> None:
        prep = tmp_path / "_prep"
        prep.mkdir()
        (prep / PLAN_FILENAME).write_text("{", encoding="utf-8")
        assert _load_plan_lookup(tmp_path, default_config()) is None

    def test_verify_entry_identity_size_mtime_and_booleans(self, tmp_path: Path) -> None:
        path = tmp_path / "a.jpg"
        path.write_bytes(b"contenu")
        stat = path.stat()
        entry = {
            "source_size_bytes": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
        }
        row = {"destination_relative_path": "a.jpg"}

        assert _verify_entry_identity(tmp_path, "partial", entry, row) is True
        assert (
            _verify_entry_identity(
                tmp_path,
                "partial",
                {**entry, "source_size_bytes": True},
                row,
            )
            is False
        )
        assert (
            _verify_entry_identity(
                tmp_path,
                "partial",
                {**entry, "source_size_bytes": stat.st_size + 1},
                row,
            )
            is False
        )
        assert (
            _verify_entry_identity(
                tmp_path,
                "partial",
                {**entry, "source_mtime_ns": stat.st_mtime_ns + 1},
                row,
            )
            is False
        )

    def test_verify_entry_identity_missing_file(self, tmp_path: Path) -> None:
        assert (
            _verify_entry_identity(
                tmp_path,
                "partial",
                {"source_size_bytes": 1, "source_mtime_ns": 1},
                {"destination_relative_path": "absent.jpg"},
            )
            is False
        )

    def test_verify_entry_identity_fingerprint_and_full_sha(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.jpg"
        path.write_bytes(b"contenu")
        stat = path.stat()
        entry = {
            "source_size_bytes": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
            "source_integrity_fingerprint": compute_integrity_fingerprint(path),
            "source_sha256_full": compute_sha256_full(path),
        }
        row = {"destination_relative_path": "a.jpg"}

        assert _verify_entry_identity(tmp_path, "partial", entry, row) is True
        assert (
            _verify_entry_identity(
                tmp_path,
                "partial",
                {**entry, "source_integrity_fingerprint": "faux"},
                row,
            )
            is False
        )
        assert (
            _verify_entry_identity(
                tmp_path,
                "full",
                {**entry, "source_sha256_full": "faux"},
                row,
            )
            is False
        )
        # En mode partiel, le SHA complet du plan n'est pas vérifié.
        assert (
            _verify_entry_identity(
                tmp_path,
                "partial",
                {**entry, "source_sha256_full": "faux"},
                row,
            )
            is True
        )
        # En mode full, le SHA-256 complet est exigé avant tout calcul.
        monkeypatch.setattr(
            metashape_launcher,
            "compute_sha256_full",
            lambda _p: pytest.fail("SHA-256 calculé alors que le plan est incomplet"),
        )
        assert (
            _verify_entry_identity(
                tmp_path,
                "full",
                {**entry, "source_sha256_full": None},
                row,
            )
            is False
        )
        # Contrôles moins coûteux en échec : pas de calcul SHA-256 complet.
        assert (
            _verify_entry_identity(
                tmp_path,
                "full",
                {**entry, "source_integrity_fingerprint": "faux"},
                row,
            )
            is False
        )


class TestBuildImagesList:
    def test_keeps_supported_root_files_sorted_and_deduplicated(
        self, tmp_path: Path, frozen_cfg: Mapping[str, Any]
    ) -> None:
        for name in ("b.JPG", "a.cr2", "c.txt"):
            (tmp_path / name).write_bytes(b"x")
        write_mapping(
            tmp_path,
            [
                mapping_row("b.JPG", source="r1.jpg"),
                mapping_row("a.cr2"),
                mapping_row("b.JPG", source="r2.jpg"),
                mapping_row("c.txt"),
            ],
        )

        images, discarded = build_images_list(tmp_path, frozen_cfg)

        assert [path.name for path in images] == ["a.cr2", "b.JPG"]
        assert discarded == 1

    def test_discards_subdirectories_reserved_empty_and_missing(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "ok.jpg").write_bytes(b"x")
        write_mapping(
            tmp_path,
            [
                mapping_row("ok.jpg"),
                mapping_row("sub/a.jpg"),
                mapping_row("CON.jpg"),
                mapping_row(""),
                mapping_row("absent.jpg"),
            ],
        )

        images, discarded = build_images_list(tmp_path, default_config())

        assert [path.name for path in images] == ["ok.jpg"]
        assert discarded == 4

    def test_discards_symlink_outside_source(self, tmp_path: Path) -> None:
        source = tmp_path / "source"
        outside = tmp_path / "outside"
        source.mkdir()
        outside.mkdir()
        secret = outside / "secret.jpg"
        secret.write_bytes(b"secret")
        link = source / "link.jpg"
        try:
            link.symlink_to(secret)
        except (OSError, NotImplementedError):
            pytest.skip("Création de liens symboliques non autorisée sur cet environnement.")

        write_mapping(source, [mapping_row("link.jpg")])
        images, discarded = build_images_list(source, default_config())
        assert images == []
        assert discarded == 1

    def test_discards_reparse_destination_inside_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        marked = tmp_path / "a.jpg"
        marked.write_bytes(b"photo")
        write_mapping(tmp_path, [mapping_row("a.jpg")])
        mark_reparse_point(monkeypatch, marked)

        images, discarded = build_images_list(tmp_path, default_config())

        assert images == []
        assert discarded == 1
        assert marked.read_bytes() == b"photo"

    def test_skipped_already_done_requires_plan_identity_partial_vs_full(
        self, tmp_path: Path
    ) -> None:
        head = b"H" * 4096
        tail = b"T" * 4096
        path = tmp_path / "a.jpg"
        path.write_bytes(head + (b"A" * 12000) + tail)
        stat = path.stat()
        write_mapping(
            tmp_path,
            [mapping_row("a.jpg", source="original.jpg", result="skipped_already_done")],
        )
        operation = {
            "status": "Accepted",
            "source_relative_path": "original.jpg",
            "source_size_bytes": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
            "source_integrity_fingerprint": compute_integrity_fingerprint(path),
            "source_sha256_full": compute_sha256_full(path),
            "preflight_result": "ready",
            "destination_relative_path": "a.jpg",
        }
        write_plan(tmp_path, [operation], mode="partial")

        images, discarded = build_images_list(tmp_path, default_config())
        assert [item.name for item in images] == ["a.jpg"]
        assert discarded == 0

        # Altération uniquement au milieu en conservant taille, mtime_ns et tête/queue 4 Ko :
        # accepté en mode partial, rejeté en mode full.
        path.write_bytes(head + (b"B" * 12000) + tail)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        images_p, discarded_p = build_images_list(tmp_path, default_config())
        assert [item.name for item in images_p] == ["a.jpg"]
        assert discarded_p == 0

        write_plan(tmp_path, [operation], mode="full")
        images_f, discarded_f = build_images_list(tmp_path, default_config())
        assert images_f == []
        assert discarded_f == 1

    def test_full_renamed_rows_do_not_compute_full_sha(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.jpg"
        path.write_bytes(b"photo")
        stat = path.stat()
        write_mapping(tmp_path, [mapping_row("a.jpg", source="a.jpg")])
        entry = {
            "status": "Accepted",
            "source_relative_path": "a.jpg",
            "source_size_bytes": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
            "source_integrity_fingerprint": compute_integrity_fingerprint(path),
            "source_sha256_full": "sha-presente",
            "preflight_result": "ready",
            "destination_relative_path": "a.jpg",
        }
        write_plan(tmp_path, [entry], mode="full")
        monkeypatch.setattr(
            metashape_launcher,
            "compute_sha256_full",
            lambda _p: pytest.fail("SHA-256 complet calculé pour une ligne renamed"),
        )

        images, discarded = build_images_list(tmp_path, default_config())

        assert [item.name for item in images] == ["a.jpg"]
        assert discarded == 0

    def test_verify_entry_identity_uses_extended_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.jpg"
        path.write_bytes(b"photo")
        stat = path.stat()
        entry = {
            "source_size_bytes": stat.st_size,
            "source_mtime_ns": stat.st_mtime_ns,
            "source_integrity_fingerprint": compute_integrity_fingerprint(path),
        }
        calls: list[Path] = []

        def spy_extended(path: Path) -> Path:
            calls.append(path)
            return path

        monkeypatch.setattr(
            metashape_launcher, "extended_path", spy_extended, raising=False
        )
        assert _verify_entry_identity(
            tmp_path, "partial", entry, {"destination_relative_path": "a.jpg"}
        ) is True
        assert calls == [path]

    def test_skipped_already_done_without_plan_is_discarded(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "a.jpg").write_bytes(b"x")
        write_mapping(
            tmp_path,
            [mapping_row("a.jpg", result="skipped_already_done")],
        )
        images, discarded = build_images_list(tmp_path, default_config())
        assert images == []
        assert discarded == 1

    def test_custom_prep_dir_and_renamed_rows(self, tmp_path: Path) -> None:
        (tmp_path / "a.jpg").write_bytes(b"x")
        config = default_config()
        config["preparation"]["prep_dir"] = "travail"
        write_mapping(tmp_path, [mapping_row("a.jpg")], prep_name="travail")

        images, discarded = build_images_list(tmp_path, config)

        assert [path.name for path in images] == ["a.jpg"]
        assert discarded == 0


class TestImportSummary:
    def test_split_marker_keeps_readable_lines_and_last_marker(self) -> None:
        assert _split_summary_marker("") == ("", None)
        clean, marker = _split_summary_marker(
            'ligne 1\n__PDFA_IMPORT_SUMMARY__:{"x": 1}\nligne 2\n__PDFA_IMPORT_SUMMARY__:{"x": 2}\n'
        )
        assert clean == "ligne 1\nligne 2"
        assert marker == '__PDFA_IMPORT_SUMMARY__:{"x": 2}'

    def test_parse_valid_summary(self) -> None:
        clean, summary = _parse_import_summary(
            'Projet créé\n__PDFA_IMPORT_SUMMARY__:{"imported": 2, "requested": 3}'
        )
        assert clean == "Projet créé"
        assert summary == {"imported": 2, "requested": 3}

    def test_no_marker_returns_no_summary(self) -> None:
        clean, summary = _parse_import_summary("sortie simple")
        assert clean == "sortie simple"
        assert summary is None

    def test_invalid_json_keeps_original_output(self) -> None:
        output = "sortie\n__PDFA_IMPORT_SUMMARY__:{pas du json}"
        clean, summary = _parse_import_summary(output)
        assert clean == output
        assert summary is None

    def test_non_dict_json_is_ignored(self) -> None:
        output = "sortie\n__PDFA_IMPORT_SUMMARY__:[1, 2]"
        clean, summary = _parse_import_summary(output)
        assert clean == output
        assert summary is None

    def test_format_ignored_extensions(self) -> None:
        assert _format_ignored_extensions({}) == ""
        assert (
            _format_ignored_extensions(
                {
                    "ignored_counts_by_ext": {".cr2": 2, ".heic": 1},
                    "errors_by_ext": {".cr2": "unsupported"},
                }
            )
            == ".cr2 : 2 (unsupported), .heic : 1"
        )


class TestWriteImportArtifacts:
    def test_writes_images_list_utf8_no_bom_and_valid_script(
        self, tmp_path: Path
    ) -> None:
        first = tmp_path / "a.jpg"
        second = tmp_path / "b.cr2"
        first.write_bytes(b"x")
        second.write_bytes(b"y")
        write_mapping(tmp_path, [mapping_row("a.jpg"), mapping_row("b.cr2")])
        psx = tmp_path / "Trip.psx"

        artifacts = write_import_artifacts(tmp_path, default_config(), psx)

        assert isinstance(artifacts, ImportArtifacts)
        assert artifacts.script_path == tmp_path / "_prep" / IMPORT_SCRIPT_NAME
        assert artifacts.images_path == tmp_path / "_prep" / IMAGES_LIST_NAME
        assert artifacts.psx_path == psx
        assert artifacts.image_count == 2

        data = artifacts.images_path.read_bytes()
        assert not data.startswith(b"\xef\xbb\xbf")
        assert data.decode("utf-8").splitlines() == [str(first), str(second)]

        script = artifacts.script_path.read_text(encoding="utf-8")
        ast.parse(script)
        assert "import Metashape" in script
        assert "chunk.addPhotos(batch)" in script
        assert "__PDFA_IMPORT_SUMMARY__:" in script
        assert "batches.setdefault(ext, [])" in script
        assert "photos demandées :" in script
        assert "importées / " in script and "demandées, " in script
        assert "ignorées{detail}" in script
        assert "print(f'{len(photos)} photos demandées : {requested_by_ext}', flush=True)" in script
        assert "print('0 photos demandées', flush=True)" in script
        assert "flush=True," in script
        assert repr(str(artifacts.images_path)) in script
        assert repr(str(psx)) in script

    def test_import_script_serializes_summary_as_ascii(self, tmp_path: Path) -> None:
        script = metashape_launcher._render_import_script(
            tmp_path / "_prep" / IMAGES_LIST_NAME,
            tmp_path / "Trip.psx",
        )

        assert "ensure_ascii=True" in script
        assert "ensure_ascii=False" not in script

    def test_empty_list_still_written(self, tmp_path: Path) -> None:
        artifacts = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )
        assert artifacts.image_count == 0
        assert artifacts.images_path.read_text(encoding="utf-8") == ""

    def test_explicit_images_and_newline_rejection(self, tmp_path: Path) -> None:
        images = (tmp_path / "b.jpg", tmp_path / "a.jpg")
        artifacts = write_import_artifacts(
            tmp_path,
            default_config(),
            tmp_path / "Trip.psx",
            images=images,
        )
        assert artifacts.image_count == 2
        assert artifacts.images_path.read_text(encoding="utf-8").splitlines() == [
            str(images[0]),
            str(images[1]),
        ]

        with pytest.raises(ValueError):
            write_import_artifacts(
                tmp_path,
                default_config(),
                tmp_path / "Trip.psx",
                images=(tmp_path / "bad\nname.jpg",),
            )

    def test_rejects_reparse_images_file_without_overwrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        images_path = tmp_path / "_prep" / IMAGES_LIST_NAME
        images_path.parent.mkdir()
        images_path.write_bytes(b"original")
        mark_reparse_point(monkeypatch, images_path)

        with pytest.raises(ValueError, match="reparse point"):
            write_import_artifacts(
                tmp_path,
                default_config(),
                tmp_path / "Trip.psx",
                images=(tmp_path / "a.jpg",),
            )

        assert images_path.read_bytes() == b"original"
        assert not (tmp_path / "_prep" / IMPORT_SCRIPT_NAME).exists()

    def test_preserves_preexisting_diagnostic_artifacts(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "a.jpg").write_bytes(b"photo")
        write_mapping(tmp_path, [mapping_row("a.jpg")])
        prep = tmp_path / "_prep"
        base_images = prep / IMAGES_LIST_NAME
        base_script = prep / IMPORT_SCRIPT_NAME
        base_images.write_text("diagnostic-images", encoding="utf-8")
        base_script.write_text("diagnostic-script", encoding="utf-8")

        artifacts = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )

        assert base_images.read_text(encoding="utf-8") == "diagnostic-images"
        assert base_script.read_text(encoding="utf-8") == "diagnostic-script"
        assert artifacts.images_path != base_images
        assert artifacts.script_path != base_script
        assert artifacts.images_path.is_file()
        assert artifacts.script_path.is_file()
        assert repr(str(artifacts.images_path)) in artifacts.script_path.read_text(
            encoding="utf-8"
        )
        _cleanup_import_artifacts(artifacts)
        assert not artifacts.images_path.exists()
        assert not artifacts.script_path.exists()
        assert base_images.read_text(encoding="utf-8") == "diagnostic-images"
        assert base_script.read_text(encoding="utf-8") == "diagnostic-script"

    def test_isolates_two_runs_without_overwriting_first(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "a.jpg").write_bytes(b"photo")
        write_mapping(tmp_path, [mapping_row("a.jpg")])

        first = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )
        first_images = first.images_path.read_text(encoding="utf-8")
        first_script = first.script_path.read_text(encoding="utf-8")
        second = write_import_artifacts(
            tmp_path, default_config(), tmp_path / "Trip.psx"
        )

        assert second.images_path != first.images_path
        assert second.script_path != first.script_path
        assert first.images_path.read_text(encoding="utf-8") == first_images
        assert first.script_path.read_text(encoding="utf-8") == first_script
        assert second.images_path.is_file()
        assert second.script_path.is_file()

        _cleanup_import_artifacts(second)
        assert first.images_path.is_file()
        assert first.script_path.is_file()
        assert not second.images_path.exists()
        assert not second.script_path.exists()

    def test_generated_import_script_execution_with_fake_metashape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _run_generated(
            images: list[Path],
            *,
            raise_exts: set[str] | None = None,
            skip_names: set[str] | None = None,
            cam_path_mode: str = "full",
        ) -> tuple[int, str, Path]:
            psx = tmp_path / "proj.psx"
            if psx.exists():
                psx.unlink()
            artifacts = write_import_artifacts(
                tmp_path, default_config(), psx, images=images
            )
            script = artifacts.script_path.read_text(encoding="utf-8")

            class _FakePhoto:
                def __init__(self, path: str) -> None:
                    self.path = path

            class _FakeCam:
                def __init__(self, path: str) -> None:
                    self.photo = _FakePhoto(path)

            class _FakeChunk:
                def __init__(self) -> None:
                    self.cameras: list[_FakeCam] = []

                def addPhotos(self, batch: list[str]) -> None:
                    for raw in batch:
                        ext = Path(raw).suffix.lower()
                        if raise_exts and ext in raise_exts:
                            raise RuntimeError(f"Format {ext} refusé")
                        if skip_names and Path(raw).name in skip_names:
                            continue
                        stored = Path(raw).name if cam_path_mode == "basename" else raw
                        self.cameras.append(_FakeCam(stored))

            class _FakeDoc:
                def addChunk(self) -> _FakeChunk:
                    return _FakeChunk()

                def save(self, out_path: str) -> None:
                    Path(out_path).write_text("psx", encoding="utf-8")

            fake_mod = types.ModuleType("Metashape")
            fake_mod.Document = _FakeDoc  # type: ignore[attr-defined]
            monkeypatch.setitem(sys.modules, "Metashape", fake_mod)

            buf = io.StringIO()
            code = 0
            with contextlib.redirect_stdout(buf):
                try:
                    exec(compile(script, str(artifacts.script_path), "exec"), {})  # noqa: S102  # nosec B102 -- script généré contrôlé, module Metashape factice
                except SystemExit as exc:
                    code = int(exc.code or 0)
            return code, buf.getvalue(), psx

        a, b, c = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.cr3"

        code, out, psx = _run_generated([a, b])
        assert code == 0 and psx.is_file()
        clean, summary = _parse_import_summary(out)
        assert clean.splitlines() == [
            "2 photos demandées : .jpg 2",
            "  - .jpg : 2 importées / 2 demandées, 0 ignorées",
            "Projet créé : 2 photos",
        ]
        assert summary == {
            "requested": 2,
            "imported": 2,
            "ignored_counts_by_ext": {},
            "ignored_files": [],
            "errors_by_ext": {},
        }

        # Import partiel avec repli par nom de base pour cam.photo.path.
        code, out, psx = _run_generated(
            [a, b, c],
            raise_exts={".cr3"},
            skip_names={"b.jpg"},
            cam_path_mode="basename",
        )
        assert code == 0 and psx.is_file()
        clean, summary = _parse_import_summary(out)
        assert summary is not None
        assert clean.splitlines()[:3] == [
            "3 photos demandées : .jpg 2, .cr3 1",
            "  - .jpg : 1 importées / 2 demandées, 1 ignorées",
            "  - .cr3 : 0 importées / 1 demandées, 1 ignorées (Format .cr3 refusé)",
        ]
        assert "Projet créé : 1 photos" in clean
        assert summary["imported"] == 1
        assert summary["ignored_counts_by_ext"] == {".jpg": 1, ".cr3": 1}
        assert set(summary["ignored_files"]) == {"b.jpg", "c.cr3"}

        # Zéro photo importée -> code 1, .psx non enregistré, ignored_files vide.
        code, out, psx = _run_generated([c], raise_exts={".cr3"})
        assert code == 1 and not psx.exists()
        clean, summary = _parse_import_summary(out)
        assert clean.splitlines()[:2] == [
            "1 photos demandées : .cr3 1",
            "  - .cr3 : 0 importées / 1 demandées, 1 ignorées (Format .cr3 refusé)",
        ]
        assert summary is not None and summary["imported"] == 0
        assert summary["ignored_files"] == []

        # Liste vide -> en-tête sans deux-points, code 1.
        code, out, psx = _run_generated([])
        assert code == 1 and not psx.exists()
        clean, summary = _parse_import_summary(out)
        assert clean.splitlines()[0] == "0 photos demandées"
        assert summary is not None and summary["requested"] == 0
