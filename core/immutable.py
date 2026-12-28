"""Utilitaires d'immuabilité profonde et de conversion vers des types natifs.

Les objets échangés via les signaux Qt doivent être immuables : ``deep_freeze``
convertit récursivement les ``Mapping`` en ``MappingProxyType`` et les
séquences/ensembles (``list``, ``tuple``, ``set``, ``frozenset``) en ``tuple``.
``to_plain`` effectue la conversion inverse, explicite, vers des types natifs
sérialisables en JSON (``dict``, ``list``, chaînes ISO, etc.), requise avant
``json.dumps``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from datetime import date
from enum import Enum
from pathlib import PurePath
from types import MappingProxyType
from typing import Any


def deep_freeze(value: Any) -> Any:
    """Gèle récursivement les conteneurs pris en charge dans ``value``.

    - ``Mapping`` (y compris ``MappingProxyType``) → nouveau
      ``MappingProxyType`` (valeurs gelées récursivement ; clés conservées
      telles quelles) ;
    - ``list`` / ``tuple`` / ``set`` / ``frozenset`` → ``tuple`` (éléments
      gelés récursivement) ;
    - tout autre objet (scalaires, ``Path``, ``date``, ``datetime``, ``Enum``,
      instances de ``dataclass``, types inconnus) est retourné tel quel, par
      référence.

    L'immuabilité n'est donc pas garantie pour ces autres objets : une
    ``dataclass`` non gelée ou un ``bytearray`` restent modifiables.
    """
    if isinstance(value, Mapping):
        return MappingProxyType({key: deep_freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(deep_freeze(item) for item in value)
    return value


def to_plain(value: Any) -> Any:
    """Convertit récursivement une structure en types natifs sérialisables JSON.

    - ``Mapping`` (dont ``MappingProxyType``) → ``dict`` (clés converties en
      ``str``, valeurs converties récursivement) ;
    - ``list`` / ``tuple`` / ``set`` / ``frozenset`` → ``list`` ;
    - ``Enum`` → ``value.value`` (sans récursion) ;
    - ``PurePath`` (dont ``Path``) → ``str`` ;
    - ``datetime`` / ``date`` → chaîne ISO 8601 ;
    - instance de ``dataclass`` → ``dict`` ``{nom_champ: valeur_convertie}`` ;
    - tout autre type est retourné tel quel (sans garantie pour ``json.dumps``).
    """
    if isinstance(value, Mapping):
        return {str(key): to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_plain(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, PurePath):
        return str(value)
    if isinstance(value, date):  # inclut ``datetime``, qui en hérite
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    return value
