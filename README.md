<p align="center">
  <img src="resources/icon.svg" alt="Icône Photogrammetry Dataset Analyser" width="80">
</p>

<h1 align="center">Photogrammetry Dataset Analyser</h1>

<p align="center">
  <a href="https://github.com/Hocine-d/photogrammetry-dataset-analyser/actions/workflows/tests.yml"><img src="https://github.com/Hocine-d/photogrammetry-dataset-analyser/actions/workflows/tests.yml/badge.svg?branch=main" alt="Tests"></a>
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-0.10.0-blue" alt="Version 0.10.0"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Licence Apache 2.0"></a>
  <img src="https://img.shields.io/badge/platform-Windows%2010%2F11%2064--bit-lightgrey" alt="Plateforme : Windows 10/11 64 bits">
</p>

<p align="center">
  <strong>Le contrôle préalable de vos jeux de photos avant Agisoft Metashape.</strong><br>
  Analyse, tri en 5 vues, préparation sans risque, rapports exportables et intégration Metashape.
</p>

Photogrammetry Dataset Analyser inspecte un dossier de prises de vue, repère les
problèmes avant le calcul, aide à trier et préparer le dataset, puis exporte des
rapports prêts à partager — **sans jamais supprimer de photo ni réencoder les
pixels**.

## Pourquoi cet outil ?

Un calcul photogrammétrique réussi se prépare **avant** Metashape :

- **Des photos exploitables ?** vitesse trop lente, ouverture très fermée, ISO
  élevé, EXIF ou GPS incomplet, fichiers illisibles…
- **Un dataset homogène ?** mélange d'appareils, d'objectifs ou de focales,
  dimensions ou balance des blancs variables, formats disparates…
- **Une séquence complète ?** trous et irrégularités temporelles, rafales,
  doublons binaires exacts, prises de vue trop rapprochées…
- **Un dossier prêt à l'emploi ?** rejets isolés dans `_Rejected/`, renommage
  chronologique incrémental (ou noms conservés), plan figé, journaux, reprise
  vérifiée et rollback.

Le tout **100 % en local** : aucune donnée ne quitte votre machine.

## Aperçu

<p align="center">
  <img src="Graphics/Espace_2_Galerie.png" alt="Explorer et trier : galerie de vignettes, filtres croisés et détail des signalements" width="100%">
  <br>
  <em><strong>Explorer et trier</strong> — galerie de vignettes, filtres croisés et détail des signalements</em>
</p>

| Analyse et vue globale | Frise temporelle |
| :---: | :---: |
| ![Tableau de bord du dataset](Graphics/Espace_1.png) | ![Frise temporelle : sessions, trous et rafales](Graphics/Espace_2_Frise.png) |
| *Tableau de bord du dataset* | *Sessions, trous et rafales* |

| Carte GPS | Rapports et édition des métadonnées |
| :---: | :---: |
| ![Carte GPS : couverture, trajectoire et grille métrique](Graphics/Espace_2_Carte.png) | ![Rapports HTML/JSON/CSV et opérations EXIF/GPS](Graphics/Espace_4.png) |
| *Couverture GPS, trajectoire et grille métrique* | *Rapports et opérations EXIF/GPS* |

Les vues **Carte GPS** et **Frise temporelle** s'exportent aussi en PNG :

| Carte GPS (PNG) | Frise temporelle (PNG) |
| :---: | :---: |
| ![Export PNG de la carte GPS](Graphics/Sortie_carte_gps.png) | ![Export PNG de la frise temporelle](Graphics/Sortie_frise_temporelle.png) |

Un exemple de rapport HTML autonome (jeu de données anonymisé) est consultable
dans [`Graphics/report_anonyme.html`](Graphics/report_anonyme.html).

## Fonctionnalités

- **Analyse complète** : scan non récursif de la racine, EXIF par lots via
  ExifTool, contrôle Pillow sous budget mémoire configurable, doublons exacts en
  3 passes et **27 règles de signalement** (7 photo, 20 dataset ; *Information* →
  *Problématique*).
- **5 vues interactives** : Tableau, Galerie, Frise temporelle, Carte GPS et
  Profil du dataset ; filtres croisés (règle, niveau, appareil, focale,
  orientation, GPS, statut) ; décisions *Conservée* / *Rejetée*.
- **Préparation transactionnelle** : rejets déplacés vers `_Rejected/`
  (illisibles dans `_Rejected/Unreadable/`), renommage chronologique incrémental
  ou noms d'origine conservés, plan figé (`_prep/preparation_plan.json`), journal
  (`_prep/rename_mapping.csv`), manifeste (`_prep/preparation_manifest.json`),
  reprise vérifiée et rollback.
- **Rapports prêts à partager** : HTML autonome, avec inventaire CSV et export
  JSON (schéma v1) optionnels dès la fin de l'analyse, **sans les coordonnées
  GPS**.
- **Intégration Agisoft Metashape** : détection automatique, création de projet
  headless par lots, ouverture et suivi d'un projet `.psx` existant.
- **Module EXIF / GPS** : export GPS en lecture seule
  (`_prep/reports/geolocalisation_<dataset>_<horodatage>.csv`), suppression des
  GPS (JPEG/TIFF) et des métadonnées (JPEG, profil ICC préservé) après
  confirmation « SUPPRIMER », avec relecture avant/après.

## Démarrage rapide

### Prérequis

- **Windows 10/11 64 bits** (cible prioritaire) et **Python 3.11+** (3.11 à 3.14 testés en CI) ;
- **ExifTool** déjà embarqué pour Windows : rien à installer ;
- **Agisoft Metashape** uniquement pour l'intégration Metashape (non fourni).

### Installation

L'application s'exécute depuis le clone du dépôt (aucun paquet `pip` autonome ni
installateur pour l'instant) :

```powershell
git clone https://github.com/Hocine-d/photogrammetry-dataset-analyser.git
cd photogrammetry-dataset-analyser
python -m venv .venv
.venv\Scripts\Activate.ps1    # PowerShell — ou .venv\Scripts\activate.bat en cmd
pip install -r requirements.txt
```

### Lancement de l'interface

```powershell
python main.py
```

1. **Analyse et vue globale** : choisissez le dossier du dataset (les photos sont
   lues à la racine, les sous-dossiers ne sont jamais parcourus) et lancez
   l'analyse.
2. **Explorer et trier** : filtrez, consultez les signalements dans les 5 vues et
   marquez les photos à rejeter.
3. **Appliquer les rejets et renommer** : appliquez la préparation, puis créez ou
   ouvrez un projet Metashape.
4. **Rapports et édition métadonnées** : exportez HTML/JSON/CSV, exportez les GPS
   ou supprimez GPS et métadonnées.

### Moteur sans interface

Analyse de la racine et export d'un rapport JSON v1 (coordonnées GPS exclues) :

```powershell
python -m core.analysis_engine <dossier> --json rapport.json
```

La configuration est lue depuis `config/settings.json` (fusionné sur les valeurs
par défaut de `config/defaults.py`). Les journaux applicatifs sont écrits avec
rotation dans `%LOCALAPPDATA%/PhotogrammetryAnalyser/logs` (ou
`~/.local/state/PhotogrammetryAnalyser/logs` en repli).

## ExifTool

La distribution officielle **ExifTool 13.61 pour Windows 64 bits** est embarquée
dans `resources/exiftool/`. L'application la recherche en priorité, puis se replie
sur l'exécutable `exiftool` du `PATH`. Elle ne l'installe ni ne le télécharge
jamais.

Sans ExifTool, l'application démarre en **mode limité** : les formats décodables
par Pillow (`.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff`, `.bmp`, `.webp`) sont
analysés (dimensions et format, champs EXIF vides), les formats RAW/HEIC
(`.heic`, `.heif`, `.cr2`, `.cr3`, `.nef`, `.arw`, `.dng`, `.rw2`, `.orf`, `.raf`)
sont classés `unreadable`, et le signalement `exif_analysis_incomplete` est
produit.

Sur les autres systèmes, installez `exiftool` dans le `PATH` (paquet système ou
distribution officielle sur <https://exiftool.org/>).

## Intégrité, sécurité et confidentialité

- **Aucune photo supprimée, aucun pixel réencodé** : la préparation ne fait que
  déplacer et renommer sans jamais écraser ; seule la suppression de métadonnées
  via le module EXIF modifie un fichier en place, après confirmation explicite.
- **Empreinte partielle par défaut** (`sha256_size_head4k_tail4k_v1`) : 8 Ko lus
  par photo (4 Ko de tête + 4 Ko de queue, ou contenu complet pour les fichiers
  ≤ 8 Ko), avec contrôle de la taille et de `mtime_ns` avant/après. Suffisante
  pour le contrôle de fraîcheur, la préparation et la reprise, elle ne prouve
  pas l'identité binaire intégrale.
- **SHA-256 complet** pour les doublons exacts, le mode renforcé
  (`preparation.integrity_mode = "full"`) et l'option
  `preparation.compute_full_sha256 = true`.
- **Traçabilité EXIF** : empreintes partielles `fingerprint_before` /
  `fingerprint_after` dans `_prep/exif_edit_mapping.csv` (ou
  `_prep/exif_edit_mapping_v2.csv` si le journal existant porte un en-tête
  historique non reconnu).
- **Écritures atomiques, aucun écrasement silencieux, aucun appel réseau** :
  l'application et ses rapports restent strictement locaux.

## État du projet et limites connues

- **Version 0.10.0**, dernière version publiée ; les évolutions sont consignées
  dans [`CHANGELOG.md`](CHANGELOG.md).
- **Pas d'installateur ni de paquet `pip`** : lancement depuis les sources
  uniquement (`python main.py`).
- **Windows prioritaire** : l'interface et l'ExifTool embarqué ciblent Windows
  10/11 64 bits ; hors Windows, `exiftool` doit être présent dans le `PATH`.
- **Metashape requis** pour l'intégration Metashape (non fourni).
- **Dette de typage** : `mypy` est bloquant sur la production non-Qt
  (41 fichiers) ; la dette restante concerne les stubs PySide6 dans `tests/`
  (contrôle informatif en CI) et `gui/`.
- **Empreinte partielle par défaut** : voir la note ci-dessus.

## Développement & contribution

Les rapports de bogues et propositions d'amélioration sont bienvenus via les
[issues](https://github.com/Hocine-d/photogrammetry-dataset-analyser/issues).

CI GitHub Actions sous Windows (Python 3.11 à 3.14) : suite complète avec
couverture (1 963 tests, ~93 % sur `config/`, `core/`, `readers/`,
`rules/`, `services/` et `gui/`), 5 répétitions des tests Qt sensibles, `ruff`
bloquant et `mypy` bloquant sur `config/ core/ readers/ rules/ services/`
(41 fichiers ; contrôle `tests/` informatif).

```powershell
pip install -r requirements.txt -r requirements-dev.txt

python -m pytest
python -m ruff check config core readers rules services gui main.py tests
python -m mypy --check-untyped-defs config/ core/ readers/ rules/ services/
```

`tests/conftest.py` force `QT_QPA_PLATFORM=offscreen` (aucune fenêtre ne s'ouvre).
Carte de la suite et de l'outillage : [`tests/README.md`](tests/README.md).

## Structure

```text
main.py        point d'entrée de l'interface graphique
config/        configuration (defaults.py, loader.py, settings.json)
core/          moteur : modèles, scan, analyse, doublons, décisions, sérialisation
readers/       empreintes, Pillow, client ExifTool, lecteur EXIF
rules/         règles de signalement, catalogue, profil et messages
services/      préparation, opérations fichiers, rapports, Metashape, EXIF
gui/           interface PySide6 (4 espaces de travail, 7 panneaux, vues et dialogues)
resources/     icônes et distribution Windows d'ExifTool embarquée
Graphics/      captures d'écran et exemples de rapports
tests/         suite pytest organisée en miroir des couches
```

Les couches `config/`, `core/`, `readers/`, `rules/` et `services/` sont
**sans Qt** ; `rules/` est pur (aucune I/O disque) et `readers/` n'importe jamais
`rules/`.

## Licence

Distribué sous **Apache License 2.0** — voir [`LICENSE`](LICENSE) et
[`NOTICE.txt`](NOTICE.txt).

Le composant tiers **ExifTool** (`resources/exiftool/`, distribution Windows par
Phil Harvey) n'est pas couvert par la licence Apache 2.0 de ce dépôt et reste
soumis à sa propre licence — voir
[`resources/exiftool/LICENSE`](resources/exiftool/LICENSE) ainsi que les notices
Perl de `exiftool_files/`.
