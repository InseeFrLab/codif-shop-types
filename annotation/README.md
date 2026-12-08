# Application d'annotation

Application web locale pour relire à la main un fichier codé par `run.py`. Pour chaque magasin, on indique si le code proposé par le pipeline est **juste**, **faux** ou **douteux**. On peut aussi donner le code attendu et un commentaire. Ces annotations servent à mesurer la qualité du pipeline.

## Lancer l'application

```bash
uv run -m annotation.app                       # puis ouvrir l'adresse affichée (proxy code-server)
uv run -m annotation.app s3://…/runs/<run_id>/<nom>_coded.parquet --annotateur "Prénom Nom"
uv run -m annotation.app --runs-dir data/runs --nomenclature data/nmcl.csv   # sans S3
```

| Option | Rôle | Défaut |
|---|---|---|
| `fichier` | fichier codé à ouvrir au démarrage (`s3://` ou local) | aucun : écran d'accueil |
| `--port` | port local | `5000` |
| `--runs-dir` | dossier des runs proposés à l'accueil | `runs/` du S3 |
| `--annotateur` | nom inscrit dans les annotations et l'export | `GIT_USER_NAME`, sinon l'utilisateur système |
| `--nomenclature` | nomenclature, si le run n'a pas de `run.json` | `nmcl_magasins_exemples.csv` du S3 |
| `--dossier` | dossier des annotations locales | `data/annotations` |

Le serveur n'écoute que sur `127.0.0.1` et n'a pas d'authentification. On l'ouvre dans le navigateur par le proxy de code-server, `https://<service>/proxy/<port>/`, dont l'adresse s'affiche au démarrage.

## Fonctionnalités

- **Ouvrir un fichier** : choisir un run dans la liste du S3 ou du dossier local, saisir un chemin, ou envoyer un Parquet depuis l'ordinateur.
- **Annoter** : verdict juste, faux ou doute, code attendu choisi dans l'arbre de la nomenclature (avec recherche), et commentaire.
- **Comprendre le code proposé** : pour chaque ligne, l'application affiche les règles regex qui s'appliquent (recalculées avec les règles actuelles, et les écarts avec le run sont signalés). Elle affiche aussi la trace du LLM : recherches web, résultats lus, justification et confiance.
- **Vérifier sur le web** : recherche Google ou Maps du libellé en un clic.
- **Filtrer et trier la file** : par verdict (non annotées, faux à compléter…), méthode, confiance du LLM ou drapeau de relecture. La file est dans l'ordre du fichier ou par priorité de relecture.
- **Bilan** : taux juste, faux et doute, au total et par confiance du LLM. Les taux ne portent que sur le début du fichier annoté sans trou, car l'échantillon est dans un ordre aléatoire et ce début reste donc représentatif.
- **Exporter** : vers le S3, ou en téléchargement Parquet ou CSV.
- **Raccourcis clavier** (`?` dans l'application pour la liste complète) :

| Touche | Action |
|---|---|
| `j` / `f` / `d` | verdict juste / faux / doute |
| `x` | effacer le verdict |
| `↑` / `↓` | ligne précédente / suivante |
| `u` | prochaine ligne non annotée |
| `g` / `G` / `m` | recherche Google / Google exacte / Maps |
| `/` | chercher dans la nomenclature |
| `c` | aller au commentaire |
| `Ctrl+Entrée` | enregistrer le commentaire et passer à la ligne suivante |
| `b` | bilan |

## Où vont les données

1. **Copie locale** : à l'ouverture, le fichier codé et sa nomenclature sont copiés dans `data/annotations/fichiers/`. On travaille sur cette copie, ce qui permet d'annoter même si le jeton S3 a expiré. Le bouton « Recharger » recopie la source, par exemple après un `--resume` du run.
2. **Annotations locales** : chaque clic est ajouté tout de suite à `data/annotations/<cle>.jsonl`. Si la page ou le serveur s'arrête, rien n'est perdu. Pour une même ligne, le dernier enregistrement l'emporte.
3. **Export S3** : seul le bouton « Exporter vers le S3 » écrit sur le S3, dans `runs/<run_id>/annotations/annotations_<annotateur>.parquet`. Chaque export remplace le précédent. Une boîte d'aperçu s'ouvre d'abord : il faut cliquer sur « Exporter » dans cette boîte pour écrire. Si l'export existant contient des lignes absentes en local (annotées depuis un autre service), le bouton « Récupérer l'export S3 » les rapatrie avant l'écriture.

Certaines annotations ne sont pas exportées :
- les annotations **orphelines**, quand le libellé, la commune ou l'ID ne correspondent plus à la ligne ;
- les annotations **périmées**, quand le code du pipeline a changé depuis l'annotation, par exemple parce que le run a été repris.

Le fichier exporté reprend les colonnes d'entrée (avec leurs types), les colonnes utiles du pipeline et les colonnes de l'annotation : `verdict`, `code_attendu`, `libelle_attendu`, `commentaire`, `annotateur`, `horodatage`, `recherche_web`, `ordre`, `run_id`, `source`.

Pour vérifier un export, en lecture seule :

```bash
uv run -m annotation.verifier_export s3://…/runs/<run_id>/annotations/annotations_<annotateur>.parquet
```

L'explorateur de fichiers du S3 peut afficher une ancienne version d'un fichier remplacé. En cas de doute, relisez l'export avec cette commande.

## Stack technique

- **Serveur** : Python, bibliothèque standard uniquement (`http.server.ThreadingHTTPServer`), sans framework ni nouvelle dépendance.
- **Données** : DuckDB pour lire et écrire le Parquet, en local ou sur le S3 via le secret construit depuis les variables `AWS_*` (`common/s3.py`).
- **Interface** : une page HTML et du JavaScript sans framework ni CDN (`static/`). Toutes les adresses sont relatives, car elles passent par le proxy de code-server.
- **Sécurité** : écoute locale uniquement, politique CSP stricte, en-tête `X-Requested-With` exigé sur les POST, fichiers statiques limités à une liste blanche, DOM construit uniquement avec `textContent`.

| Fichier | Rôle |
|---|---|
| `app.py` | serveur, routes `api/*`, état du fichier ouvert, export S3 |
| `donnees.py` | liste des runs, ouverture et copie locale, nomenclature, détail d'une ligne (regex, trace LLM) |
| `stockage.py` | annotations JSONL, rattachement aux lignes, exports Parquet et CSV |
| `static/` | page (`index.html`, `app.js`, `style.css`) |
| `verifier_export.py` | relecture d'un export avec DuckDB |
