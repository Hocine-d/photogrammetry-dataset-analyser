"""Tests du gel profond et de la conversion JSON (core.immutable)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from types import MappingProxyType

import pytest

from core.immutable import deep_freeze, to_plain


class Color(str, Enum):
    RED = "red"
    BLUE = "blue"


@dataclass(frozen=True)
class Payload:
    path: Path
    color: Color
    created: datetime


class TestDeepFreeze:
    def test_mapping_becomes_read_only_proxy(self) -> None:
        source = {"a": 1}
        frozen = deep_freeze(source)
        assert isinstance(frozen, MappingProxyType)
        assert frozen["a"] == 1
        with pytest.raises(TypeError):
            frozen["a"] = 2  # type: ignore[index]

    def test_nested_structures_are_frozen_recursively(self) -> None:
        frozen = deep_freeze({"list": [1, {"inner": [2]}], "tuple": (3,)})
        assert frozen["list"] == (1, MappingProxyType({"inner": (2,)}))
        assert isinstance(frozen["tuple"], tuple)
        with pytest.raises(TypeError):
            frozen["list"][1]["inner"] = ()  # type: ignore[index]

    def test_sequences_become_tuples(self) -> None:
        for value in ([1, 2], (1, 2), {1, 2}, frozenset({1, 2})):
            frozen = deep_freeze(value)
            assert isinstance(frozen, tuple)
            assert set(frozen) == {1, 2}

    def test_atomic_values_are_preserved(self) -> None:
        now = datetime(2026, 11, 24, 12, 30)
        for value in ("text", 1, 1.5, True, None, b"bytes", Path("a/b"), now, Color.RED, date(2026, 1, 1)):
            assert deep_freeze(value) is value

    def test_frozen_dataclass_instance_is_preserved(self) -> None:
        payload = Payload(Path("a"), Color.RED, datetime(2026, 1, 1))
        assert deep_freeze(payload) is payload

    def test_original_mapping_is_not_modified(self) -> None:
        source = {"a": [1, 2]}
        frozen = deep_freeze(source)
        assert source == {"a": [1, 2]}
        assert isinstance(source["a"], list)
        assert isinstance(frozen["a"], tuple)


class TestToPlain:
    def test_mapping_and_sequences_become_json_structures(self) -> None:
        frozen = deep_freeze({"a": (1, 2), "b": {"c": 3}})
        assert to_plain(frozen) == {"a": [1, 2], "b": {"c": 3}}

    def test_path_datetime_and_enum_are_serialized(self) -> None:
        payload = Payload(Path("a/b.jpg"), Color.BLUE, datetime(2026, 1, 2, 3, 4, 5))
        assert to_plain(payload) == {
            "path": str(Path("a/b.jpg")),
            "color": "blue",
            "created": "2026-01-02T03:04:05",
        }

    def test_date_is_serialized_as_isoformat(self) -> None:
        assert to_plain(date(2026, 11, 24)) == "2026-11-24"

    def test_frozen_structure_is_json_serializable(self) -> None:
        frozen = deep_freeze({"a": [1, {"b": Path("x")}], "c": Color.RED})
        assert json.dumps(to_plain(frozen)) == '{"a": [1, {"b": "x"}], "c": "red"}'
