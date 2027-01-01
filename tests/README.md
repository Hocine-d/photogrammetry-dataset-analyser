# Tests — Photogrammetry Dataset Analyser

Carte d'entrée de la suite `tests/` : commandes, niveaux de tests, outillage
partagé et choix assumés. Les tests travaillent dans `tmp_path` avec des
doubles explicites et ne touchent jamais aux données réelles.

## Lancer les tests

Depuis la racine du dépôt (remplacer `python` par `.venv\Scripts\python.exe`
si l'environnement virtuel local est utilisé) :

```powershell
python -m pytest -ra
```

`tests/conftest.py` force `QT_QPA_PLATFORM=offscreen` avant tout import Qt :
aucune fenêtre ne s'ouvre. Commandes utiles :

```powershell
# Suite complète avec couverture (comme en CI)
python -m pytest tests --cov=config --cov=core --cov=readers --cov=rules --cov=services --cov=gui --cov-report=term-missing -ra

# Stabilité Qt : 5 répétitions du couple fenêtre principale / coordinateur
1..5 | ForEach-Object {
    python -m pytest tests/gui/test_gui_main_window.py tests/gui/test_gui_worker_runner.py -q
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# Qualité
python -m ruff check config core readers rules services gui main.py tests
python -m mypy --check-untyped-defs config/ core/ readers/ rules/ services/
```

La CI (`.github/workflows/tests.yml`) exécute la suite complète avec couverture
sous Windows (Python 3.11 à 3.14), la boucle Qt × 5, Ruff bloquant (production
et tests) et Mypy bloquant sur la production non Qt. Le contrôle Mypy sur
`tests/` reste informatif (`continue-on-error`).

## Organisation et niveaux de tests

La suite est rangée en sous-dossiers miroir des couches de production
(`config/`, `core/`, `readers/`, `rules/`, `services/`, `gui/`). La racine de
`tests/` ne garde que la configuration (`conftest.py`), les fabriques
(`factories.py`), les helpers transverses, `test_architecture.py` et
`test_main.py`.

| Niveau | Emplacement / fichiers représentatifs | Ce qui est protégé |
| :--- | :--- | :--- |
| Invariants d'architecture | `test_architecture.py` (racine) | Analyse AST des sources de production : couches non GUI sans PySide6 ni `gui.*`, modules `gui/` sans Qt ou sans import `gui.*`, pureté de `rules/`, `readers/` sans `rules/`, absence de cycle `results_view` → `timeline_view`. |
| Unitaires purs (sans Qt) | `config/test_config.py`, `core/test_*.py` (`test_models.py`, `test_analysis_engine.py`, `test_read_mode.py`, `test_time_range.py`, …), `rules/test_*.py` (`test_*_rules.py`, `test_messages.py`, `test_profile.py`, `test_registry.py`, `test_catalog.py`, …) | Modèles gelés, configuration, décisions, empreintes, doublons, moteur d'analyse, plages temporelles, règles et seuils, messages français, profil et catalogue. |
| Intégration `readers/` & `services/` | `readers/test_*.py` (`test_exiftool_*.py`, `test_image_reader.py`, `test_fingerprint.py`), `services/test_*.py` (`test_dataset_preparer.py`, `test_file_operations.py`, `test_exif_editor.py`, `test_metashape_*.py`, `test_report_*.py`) | Protocole ExifTool, lecture EXIF/Pillow, préparation transactionnelle, sécurité des écritures, lanceur Metashape et exports de rapports. |
| Contrats GUI & threading | `gui/test_gui_main_window.py`, `gui/test_gui_contracts_*.py` (threading, workflow, preparation, outputs), `gui/test_gui_worker_runner.py`, `gui/test_gui_workers.py`, `gui/test_gui_workflow_nav.py`, `gui/test_gui_workflow_state.py`, `gui/test_gui_source_artifacts.py`, `test_main.py` | Worker unique, signaux/slots et rollbacks, coquille 4 espaces, cycle analyse/préparation/export, verrouillages pendant une tâche. |
| Vues et contrats Qt (`offscreen`) | `gui/test_gui_results_model.py`, `gui/test_gui_results_panel.py`, `gui/test_gui_dashboard_and_filters.py`, `gui/test_gui_gallery_and_table.py`, `gui/test_gui_profile_view.py`, `gui/test_gui_gps_map_view.py`, `gui/test_gui_timeline_view.py`, `gui/test_gps_projection.py`, `gui/test_gui_photo_detail.py`, `gui/test_gui_preparation_errors.py`, `gui/test_gui_settings_dialog.py`, `gui/test_gui_styling.py` | Tableau, galerie, frise, carte GPS, profil, détail photo, dialogues, géométrie des panneaux et style QSS/SVG. |

## Outillage partagé

- `conftest.py` (racine) — `_isolate_global_state` (fixture autouse : handlers de
  journalisation, limites Pillow, warnings `image_reader`, registres
  `metashape_launcher`), `isolated_settings_path` (redirige `settings.json`),
  `FakeExifToolClient` / `FakeStayOpenProcess` (doubles ExifTool sans
  sous-processus), `modal_dialogs` (neutralise et enregistre les modales Qt),
  `make_main_window` (fenêtre isolée, timers arrêtés, coordinateur nettoyé),
  ainsi que `default_cfg`, `frozen_cfg`, `dataset_dir`, `make_jpeg` et
  `make_corrupt_file`.
- `factories.py` (racine) — fabriques de données immuables sans Qt ni disque
  (`make_photo`, `make_report`, `make_duplicate_plan`, `make_operation`, …).
- `gui/main_window_helpers.py` — helpers partagés des contrats `MainWindow`
  (`_install_complete_report`, `_click_widget_via_window`), non collectés.
- `gui/results_view_helpers.py` — fabriques de photos typiques (`photo_a`,
  `photo_b`, `broken`) partagées par le modèle, le tableau de bord, la galerie
  et la table, non collectées.
- `services/metashape_helpers.py` — doubles processus/registre, fabriques de
  mapping/plan/exécutable et fixture autouse `reset_launched_registry`, non
  collectés.

## Choix assumés et limites connues

- **Hors écran uniquement** : exécution sous `QT_QPA_PLATFORM=offscreen`, sans
  modale bloquante grâce à `modal_dialogs`.
- **Doubles ExifTool** : pas d'appel au binaire `exiftool.exe` dans la suite
  par défaut (fiabilité en CI multi-versions) ; un test sur binaire réel
  resterait opt-in, hors périmètre de la suite standard.
- **Canvas peints** : la carte GPS et la frise sont vérifiées par inspection
  ponctuelle d'état géométrique plutôt que par comparaison de pixels, jugée
  instable en CI.
- **Mypy `tests/` informatif** : la dette restante provient largement des stubs
  PySide6 ; le contrôle global reste en `continue-on-error`.
- **Aucun test différé** : tous les tests s'exécutent par défaut, sans marqueur
  d'exclusion ; `python -m pytest` est la référence.
