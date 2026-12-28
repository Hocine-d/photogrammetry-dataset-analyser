# Journal des modifications

Toutes les évolutions notables de ce projet sont consignées dans ce fichier.
Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) et le
versionnage respecte [Semantic Versioning](https://semver.org/lang/fr/).

## [0.9.0] - 2026-12-26

Première version publiée.

### Ajouté

- Interface PySide6 organisée en 4 espaces de travail et 7 panneaux (bandeau de
  contexte persistant, stepper à 4 boutons et navigation non linéaire : les
  espaces aval sont accessibles dès qu'un rapport existe, sans préparation
  préalable) : Analyse et vue globale (sélection du dataset, paramètres,
  progression de l'analyse et tableau de bord global) ; Explorer et trier
  (5 vues — Tableau, Galerie, Frise temporelle, Carte GPS, Profil du dataset —,
  filtres croisés, détail et décisions de rejet) ; Appliquer les rejets et
  renommer (préparation transactionnelle puis intégration Metashape) ;
  Rapports et édition métadonnées (exports HTML/JSON/CSV en lecture seule et
  module Confidentialité / Édition EXIF-GPS).
- Résolution des doublons binaires exacts proposée par confirmation à
  l'installation du rapport : les copies sont marquées rejetées, puis déplacées
  vers `_Rejected/` lors de l'application des rejets.
- Moteur d'analyse parallélisé : inventaire non récursif, lecture EXIF par lots
  via ExifTool, contrôle Pillow sous budget mémoire, détection des doublons
  binaires exacts et 26 règles de signalement.
- Préparation transactionnelle : déplacement des rejets vers `_Rejected/`,
  renommage chronologique incrémental ou conservation des noms, plan figé,
  journaux et manifeste dans `_prep/`, reprise vérifiée et archivage horodaté
  avec rollback.
- Exports : rapport HTML autonome, rapport JSON et inventaire CSV
  (coordonnées GPS exclues par défaut) ; moteur en ligne de commande
  `python -m core.analysis_engine`.
- Intégration Agisoft Metashape : détection de l'installation, création de
  projet headless par lots et ouverture de projet `.psx` existant.
- Module EXIF / GPS : export GPS en lecture seule, suppression GPS (JPEG/TIFF)
  et suppression des métadonnées (JPEG, profil ICC préservé) via session
  ExifTool `-stay_open`, avec relecture de contrôle avant/après.
- Distribution Windows 64 bits d'ExifTool 13.61 embarquée dans
  `resources/exiftool/` (soumise à sa propre licence, voir `NOTICE.txt`).

### Qualité

- Suite de 1 517 tests (1 513 passés, 4 ignorés localement faute de privilèges
  de liens symboliques sous Windows), couverture d'environ 94 % sur `config`,
  `core`, `readers`, `rules`, `services` et `gui`.
- `ruff` bloquant sur la production et les tests, avec des règles explicites
  dans `[tool.ruff]` de `pyproject.toml`.
- `mypy` bloquant sur les 37 fichiers de production non-Qt ; dette de typage
  restante sur `gui/` et `tests/` (contrôle `tests/` informatif en CI).
- Intégration continue Windows sur Python 3.11, 3.12, 3.13 et 3.14.

### Limites connues

- Application exécutable depuis les sources uniquement : pas d'installateur ni
  de paquet `pip` autonome pour l'instant.
- Windows 10/11 64 bits prioritaire ; hors Windows, `exiftool` doit être
  installé dans le `PATH`.
- Empreinte d'intégrité partielle (8 Ko par photographie) par défaut ; voir la
  note du README.
