"""Tests des empreintes d'intégrité (readers.file_fingerprint)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from readers.file_fingerprint import (
    FINGERPRINT_ALGORITHM,
    SAMPLE_LIMIT,
    compute_integrity_fingerprint,
    compute_sha256_full,
    fsync_directory,
    identity_matches,
    stat_snapshot,
)


def reference_fingerprint(data: bytes) -> str:
    """Recalcul indépendant de sha256_size_head4k_tail4k_v1."""
    digest = hashlib.sha256()
    digest.update(b"PDFA-PARTIAL-V1\x00")
    digest.update(len(data).to_bytes(8, "big"))
    if len(data) <= SAMPLE_LIMIT:
        digest.update(data)
    else:
        digest.update(data[:4096])
        digest.update(data[-4096:])
    return digest.hexdigest()


def write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_algorithm_identifiers_are_stable() -> None:
    assert FINGERPRINT_ALGORITHM == "sha256_size_head4k_tail4k_v1"
    assert SAMPLE_LIMIT == 8192


def test_small_file_is_hashed_over_full_content(tmp_path: Path) -> None:
    data = b"hello world" * 10
    path = write(tmp_path / "small.bin", data)
    assert compute_integrity_fingerprint(path) == reference_fingerprint(data)


def test_exactly_sample_limit_is_still_full_content(tmp_path: Path) -> None:
    data = bytes(range(256)) * 32  # 8192 octets
    path = write(tmp_path / "exact.bin", data)
    assert compute_integrity_fingerprint(path) == reference_fingerprint(data)


def test_large_file_uses_head_and_tail_only(tmp_path: Path) -> None:
    data = bytes(range(256)) * 200  # 51200 octets
    path = write(tmp_path / "large.bin", data)
    fingerprint = compute_integrity_fingerprint(path)
    assert fingerprint == reference_fingerprint(data)
    assert len(fingerprint) == 64


def test_files_differing_only_in_the_middle_share_a_partial_fingerprint(tmp_path: Path) -> None:
    head = b"H" * 4096
    tail = b"T" * 4096
    first = write(tmp_path / "first.bin", head + b"A" * 10_000 + tail)
    second = write(tmp_path / "second.bin", head + b"B" * 10_000 + tail)

    assert compute_integrity_fingerprint(first) == compute_integrity_fingerprint(second)


def test_small_files_differing_in_the_middle_have_distinct_fingerprints(tmp_path: Path) -> None:
    data = bytearray(b"x" * 1000)
    first = write(tmp_path / "first.bin", bytes(data))
    data[500] = ord("y")
    second = write(tmp_path / "second.bin", bytes(data))

    assert compute_integrity_fingerprint(first) != compute_integrity_fingerprint(second)


def test_fingerprint_is_deterministic(tmp_path: Path) -> None:
    data = b"same content" * 1000
    first = write(tmp_path / "first.bin", data)
    second = write(tmp_path / "second.bin", data)

    assert compute_integrity_fingerprint(first) == compute_integrity_fingerprint(second)


def test_missing_file_returns_none(tmp_path: Path) -> None:
    missing = tmp_path / "missing.bin"
    assert compute_integrity_fingerprint(missing) is None
    assert compute_sha256_full(missing) is None
    assert stat_snapshot(missing) is None
    assert not identity_matches(missing, 0, 0)


def test_directory_returns_none(tmp_path: Path) -> None:
    assert compute_integrity_fingerprint(tmp_path) is None
    assert compute_sha256_full(tmp_path) is None


def test_compute_sha256_full_matches_hashlib(tmp_path: Path) -> None:
    data = b"abc"
    path = write(tmp_path / "abc.bin", data)
    assert compute_sha256_full(path) == hashlib.sha256(data).hexdigest()


def test_identity_matches_size_and_mtime(tmp_path: Path) -> None:
    data = b"content"
    path = write(tmp_path / "file.bin", data)
    snapshot = stat_snapshot(path)
    assert snapshot is not None
    size, mtime_ns = snapshot

    assert identity_matches(path, size, mtime_ns)
    assert not identity_matches(path, size + 1, mtime_ns)
    assert not identity_matches(path, size, mtime_ns + 1)


def test_expected_identity_is_required_before_sampling(tmp_path: Path) -> None:
    path = write(tmp_path / "file.bin", b"content")
    snapshot = stat_snapshot(path)
    assert snapshot is not None
    size, mtime_ns = snapshot

    assert compute_integrity_fingerprint(
        path, expected_identity=(size, mtime_ns)
    ) == reference_fingerprint(b"content")
    assert compute_integrity_fingerprint(
        path, expected_identity=(size + 1, mtime_ns)
    ) is None
    assert compute_integrity_fingerprint(
        path, expected_identity=(size, mtime_ns + 1)
    ) is None


def test_fingerprint_io_uses_extended_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path / "file.bin", b"content")
    calls: list[Path] = []

    def spy_extended(path: Path) -> Path:
        calls.append(path)
        return path

    monkeypatch.setattr(
        "readers.file_fingerprint.extended_path", spy_extended, raising=False
    )
    monkeypatch.setattr(
        "core.durable_io.extended_path", spy_extended, raising=False
    )
    assert compute_integrity_fingerprint(path) is not None
    assert compute_sha256_full(path) is not None
    assert stat_snapshot(path) is not None
    fsync_directory(path.parent)
    assert calls == [path, path, path, path.parent]


def test_fsync_directory_is_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    closed: list[int] = []
    monkeypatch.setattr(
        "core.durable_io.os.open", lambda _path, _flags: 42
    )
    monkeypatch.setattr(
        "core.durable_io.os.fsync", synced.append
    )
    monkeypatch.setattr("core.durable_io.os.close", closed.append)

    fsync_directory(tmp_path)

    assert synced == [42]
    assert closed == [42]

    monkeypatch.setattr(
        "core.durable_io.os.open",
        lambda *_args: (_ for _ in ()).throw(OSError("dossier absent")),
    )
    fsync_directory(tmp_path / "missing")
    assert synced == [42]
    assert closed == [42]


def test_fsync_directory_ignores_close_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    closed: list[int] = []
    monkeypatch.setattr(
        "core.durable_io.os.open", lambda _path, _flags: 42
    )
    monkeypatch.setattr(
        "core.durable_io.os.fsync", synced.append
    )

    def failing_close(fd: int) -> None:
        closed.append(fd)
        raise OSError("close différé")

    monkeypatch.setattr("core.durable_io.os.close", failing_close)

    fsync_directory(tmp_path)

    assert synced == [42]
    assert closed == [42]
