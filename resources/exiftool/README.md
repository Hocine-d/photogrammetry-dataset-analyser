# ExifTool embarqué (Windows)

La distribution officielle **ExifTool pour Windows 64 bits** (version 13.61)
est fournie dans ce dossier :

```text
resources/exiftool/exiftool.exe       (exécutable, renommé depuis exiftool(-k).exe)
resources/exiftool/exiftool_files/    (ressources Perl/Strawberry nécessaires)
resources/exiftool/LICENSE            (licence d'ExifTool)
resources/exiftool/README.txt         (lisez-moi d'origine de la distribution Windows)
```

`exiftool.exe` et `exiftool_files/` doivent rester ensemble. Le fichier
`README.txt` d'origine rappelle qu'il faut renommer `exiftool(-k).exe` en
`exiftool.exe` : c'est déjà fait pour la copie embarquée.

## Autres systèmes

La distribution Perl Linux (`exiftool` + dossier `lib/`) n'est pas versionnée.
Installez ExifTool dans le `PATH` système (paquet `libimage-exiftool-perl` ou
distribution officielle sur https://exiftool.org/).

## Résolution à l'exécution

`readers/exiftool_client.py` est la seule couche qui lance ExifTool :

1. `resources/exiftool/exiftool.exe` (Windows) ;
2. `resources/exiftool/exiftool` (autres systèmes, si présent localement) ;
3. `exiftool` du `PATH`.

La disponibilité est vérifiée au démarrage par `exiftool -ver` ; en cas
d'échec, l'application passe en mode limité et le signalement
`exif_analysis_incomplete` est produit.
