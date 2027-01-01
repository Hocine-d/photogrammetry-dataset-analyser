# Journal des modifications

Toutes les évolutions notables de ce projet sont consignées dans ce fichier.
Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) et le
versionnage respecte [Semantic Versioning](https://semver.org/lang/fr/).

## [0.10.0] - 2026-12-31

### Ajouté

- Panneau Metashape : une ligne « Cette machine : … » et un bouton `Actualiser`
  indiquent le processeur, la mémoire vive, la version de Windows, l'espace
  disque libre et la configuration GPU utilisée par Metashape (ou détectée par
  Windows). L'affichage ne bloque pas l'interface ni les opérations en cours.
- Carte GPS : deux nouveaux sélecteurs.
  - `Session` isole une session de prise de vue, avec la même numérotation que
    le reste de l'application après filtrage ; le pied de la carte et l'export
    PNG indiquent la session affichée.
  - `Étiquettes` affiche sur chaque point une information au choix (aucune,
    ordre, nom du fichier, altitude ou heure), sans chevauchement ;
    l'affichage de l'ordre est masqué si le dossier mélange des dates avec et
    sans fuseau.
  La palette de couleurs est désormais fixée à « Spectral ».
- Nouvelle règle « Flash déclenché » (niveau d'information) : elle repère les
  photos prises avec le flash et les signale dans l'application, la fiche de
  détail, le rapport JSON (`flash_fired`), le tableau HTML et l'inventaire CSV
  (qui gagne une 28e colonne). Les photos sans flash ou sans information ne
  sont pas signalées.
- Export JSON facultatif : une case décochée par défaut, placée sous la case
  CSV, permet de choisir si le fichier JSON est produit. Le rapport HTML reste
  toujours exporté et le CSV reste indépendant ; la confirmation et le bilan
  final précisent si le JSON a été inclus.
- Numéro de départ configurable pour le renommage des photos (panneau
  « Préparer le dataset ») : de 0 à 999 999, 1 par défaut, remis à 1 à chaque
  nouvelle analyse. L'aperçu et la confirmation indiquent la plage finale.
- Bouton « Tout réinitialiser » dans les paramètres : remet aux valeurs par
  défaut les 20 champs des trois onglets configurables, sans toucher aux autres
  clés ni au fichier tant que `OK` n'est pas validé. Le bouton est grisé
  lorsque les champs sont déjà aux valeurs par défaut.
- Frise temporelle :
  - Un bouton `Fuseau` permet de basculer entre les dates avec et sans fuseau
    lorsqu'un dossier mélange les deux ; elles ne sont plus comparées entre
    elles. Un dossier homogène garde l'interface habituelle.
  - Un bouton `Session` isole une session de prise de vue et recalcule l'axe,
    les trous et les rafales sur sa durée ; changer de fuseau ou rendre la
    session indisponible revient à `Toutes`.
  Chaque groupe garde son propre seuil de sessions et son réglage manuel. La
  palette est fixée à « Spectral ».
- **Lecture EXIF accélérée sur les gros catalogues** : plusieurs processus
  ExifTool persistants travaillent en parallèle (jusqu'à 32 selon les
  ressources de la machine) et sont recyclés régulièrement pour limiter la
  mémoire. Le mode historique par lots reste disponible avec
  `exiftool.read_transport = "batch"`, et l'annulation reste réactive.
- **Suppression GPS / totale et export GPS plus rapides** : les vérifications
  après écriture réutilisent la session ExifTool au lieu de relancer un
  processus par fichier ; les écritures peuvent être parallélisées tout en
  conservant un journal CSV unique et sécurisé ; les lectures préalables et
  l'export GPS restent dans l'ordre attendu.
- **Nouvelles options de configuration avancées** (`None` = automatique pour
  les nombres de tâches) : `analysis.io_workers`, `exiftool.read_workers`,
  `exiftool.write_workers`, `exiftool.read_chunk_size` (50),
  `exiftool.stay_open_timeout_seconds` (30 s), `exiftool.read_transport`
  (`"stay_open"` ou `"batch"`). `analysis.max_workers` sert de plafond global.

### Corrigé

- Panneau Metashape : l'affichage des informations machine est plus fiable
  (annulation, lancement, changement de volume, chemins relatifs, GPU sous
  Windows), et l'affichage d'un disque plein ou des unités de taille est
  corrigé.
- **Un incident ExifTool n'entraîne plus l'échec de tout un lot** : les
  fichiers sains d'un lot en timeout ou incomplet sont relus en sous-groupes
  puis individuellement. Un seul fichier pathologique ne bloque donc plus ses
  voisins (notamment les RAW que Pillow ne sait pas lire), et l'annulation
  répond en moins d'une seconde.

### Modifié

- Contrôle de lecture : nouveau mode automatique (`auto`), choisi par défaut.
  L'application estime le temps nécessaire pour décoder toutes les photos et
  lit seulement les en-têtes si ce temps dépasse environ 30 secondes. Les modes
  explicites (décodage complet ou en-têtes seuls) restent prioritaires s'ils
  sont déjà enregistrés. Le choix retenu figure dans le rapport (`read_check`),
  sans changer la version du schéma.
- Regroupements insensibles à la casse et aux espaces : « Auto », « auto » et
  « AUTO » forment une seule valeur de balance des blancs dans le Profil, le
  filtre, le rapport HTML et l'alerte de variation ; il en va de même pour le
  filtre « Appareil » et les couleurs par appareil de la Carte GPS et de la
  Frise. Le libellé affiché conserve l'écriture de la première photo rencontrée.
- Les formats non décodables sont écrits en majuscules dès la lecture pour
  éviter de faux groupes de formats.
- Les versions de schéma du rapport JSON, du plan de préparation et du
  manifeste de préparation sont ramenées à 1.
- Dates et fuseaux : la Frise temporelle et les autres vues ne dépendent plus du
  fuseau horaire de l'ordinateur. Les dates sans fuseau restent à l'heure du
  boîtier et celles avec fuseau sont converties en UTC ; les sous-secondes sont
  prises en compte et les dates suspectes restent signalées.
- Seuil de sessions unifié : la Frise temporelle, la Carte GPS, le Profil du
  dataset et le rapport HTML utilisent le même calcul automatique (au moins
  30 minutes, ou 4 fois l'écart habituel) au lieu d'un réglage fixe de
  15 minutes. Dans la Frise, ce seuil reste ajustable localement, n'est pas
  modifié par le filtrage et n'affecte ni le Profil ni le rapport HTML. La
  Carte GPS garde séparées les photos avec et sans fuseau.
- **Traitement des gros datasets accéléré** : le nombre de tâches en parallèle
  s'adapte à la machine et à la mémoire disponible, pour le scan des fichiers,
  les empreintes, la détection des doublons, la préparation du renommage, le
  décodage des images et la lecture EXIF. Les structures de fin d'analyse sont
  précalculées hors de l'interface. L'ordre des renommages et les contrôles de
  sécurité de la préparation restent inchangés.
- Échanges avec ExifTool en mode `-stay_open` plus rapides : lecture par blocs,
  moins d'attentes et gestion propre des caractères UTF-8.

### Qualité

- Suite de 1 963 tests (1 959 passés, 4 ignorés localement faute de privilèges
  de liens symboliques sous Windows), couverture d'environ 93 % sur `config`,
  `core`, `readers`, `rules`, `services` et `gui`.
- `ruff` bloquant sur la production et les tests ; `mypy` bloquant sur les
  41 fichiers de production non-Qt.
- Intégration continue Windows sur Python 3.11, 3.12, 3.13 et 3.14.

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
