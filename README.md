# Classification des lieux d'achat (Budget de famille)

Code les lieux d'achat déclarés dans l'enquête Budget de famille (un libellé et une commune) dans la
nomenclature des types de magasins de la BdF :

1. des **règles regex** codent les libellés sans ambiguïté, y compris en `99` (« Commerce sans précision »)
   ceux qui ne désignent pas un lieu d'achat (`A DOMICILE`, `VIREMENT`…) ;
2. les autres libellés sont classés par un **LLM de llm.lab** (SSP Cloud), auquel on ajoute un outil de
   **recherche web** (SearXNG en local, ou l'API Serper) par function calling.


📖 Données, fonctionnement du pipeline, hypothèses et points techniques : la
**[méthodologie](https://inseefrlab.github.io/codif-shop-types/)**, publiée à chaque push sur `main`
(source : [docs/methodologie.qmd](docs/methodologie.qmd)). Schéma du processus :
[docs/processus.svg](docs/processus.svg).

## Installation

```bash
uv sync                    # dépendances (Python 3.10+)
cp .env.example .env       # puis remplir les clés llm.lab et Serper (Serper : obligatoire pour les tests et pour Argo)
./common/setup_searxng.sh  # seulement avec SEARCH_PROVIDER=searxng (installe et lance SearXNG sur :8888)
```

| Variable du `.env` | Rôle |
|---|---|
| `LLM_LAB_API_KEY`, `LLM_LAB_BASE_URL` | Accès à llm.lab (API compatible OpenAI) |
| `LLM_LAB_MODEL` | Modèle (doit gérer le function calling), ex. `qwen3-8-27b` |
| `LLM_LAB_TIMEOUT` | Délai maximal d'un appel au modèle, en secondes (défaut 120) |
| `SEARCH_PROVIDER` | `searxng` (défaut) ou `serper` |
| `SEARXNG_URL` | Défaut `http://127.0.0.1:8888` |
| `SERPER_API_KEY`, `SERPER_GL`, `SERPER_HL` | Clé Serper ; pays et langue des résultats (défaut `fr`) |
| `AWS_ENDPOINT_URL`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Adresse du S3 (`https://minio.lab.sspcloud.fr`) et compte de service, pour Argo. Dans un service du SSP Cloud, les variables `AWS_*` du service sont prioritaires |

Les données sont lues sur le S3 (`s3://projet-budget-famille/data/shop-types-classification/`) avec
les variables `AWS_*` du SSP Cloud. Toute exécution, même `--dry-run`, lit la nomenclature sur le S3
(sauf avec `--nomenclature <fichier local>`).

## Tester avant un run

```bash
uv run pytest --reel     # avant chaque run : identifiants, S3, llm.lab, Serper, puis un petit run complet (PAYANT)
uv run pytest --reseau   # les mêmes accès, sans appel payant (une clé Serper refusée n'y donne qu'une alerte)
uv run pytest            # hors réseau : configuration, et pipeline avec un faux LLM
```

À lancer depuis la racine du dépôt. Ce que vérifie chaque test est décrit dans
[test/liste_des_tests.md](test/liste_des_tests.md).

- `--reel` envoie environ 5 magasins au LLM et fait 6 à 16 recherches Serper. Des plafonds arrêtent les
  tests à 10 magasins, 40 appels au modèle (hors nouvel essai automatique d'un appel en échec) ou 20
  recherches.
- Les tests gratuits passent en premier. Quand un test échoue, ceux qui en dépendent sont sautés : si le
  jeton S3 a expiré, par exemple, aucun appel payant n'est fait.
- Les fichiers de test sont écrits dans `$S3/tests/<identifiant>/`, supprimé à la fin, même après un
  échec ou un Ctrl+C.
- Le bilan final donne les dépenses (magasins envoyés au LLM, appels au modèle, tokens, recherches Serper),
  leur détail par test, le crédit Serper au début et à la fin, et les alertes, qui ne sont pas des échecs.
- Seul Serper est testé, pas SearXNG : lancer ensuite le run avec `--search-provider serper`.

## Coder un fichier : `run.py`

L'entrée est un fichier **Parquet** (sur le S3 ou en local), avec une colonne pour le libellé
(`MAG_DEP` par défaut) et une pour la commune (`COM_DEP`). Chaque run reçoit un identifiant
(`run_JJMMAAAA_HHMM_SS_xxxx`, affiché au démarrage) et un dossier `$S3/runs/<identifiant>/` qui
contient :
- `run.json` : l'entrée et les options du run ;
- `<nom>_coded.parquet` : la sortie, avec les colonnes d'entrée (et leur type) plus les colonnes de codage ;
- `cache/` : les résultats du LLM, sauvegardés tous les 100 magasins, le temps du run (voir plus bas) ;
- `metrics.json` : ce que le run a consommé (temps réel, appels au modèle, tokens du prompt et de la
  réponse, recherches, durée moyenne, médiane et 90e centile par magasin), cumulé sur ses reprises.
  Chaque ligne de la sortie garde aussi ses propres mesures (`llm_calls`, `llm_*_tokens`, `llm_*_s`).

```bash
S3=s3://projet-budget-famille/data/shop-types-classification
uv run run.py $S3/samples/<échantillon>.parquet --dry-run    # comptes et appels LLM prévus, sans rien appeler
uv run run.py $S3/samples/<échantillon>.parquet              # nouveau run -> $S3/runs/<identifiant>/
uv run run.py --resume <identifiant>                          # reprendre un run interrompu
uv run run.py data/shops.parquet --limit 5 --runs-dir data/runs   # essai local, au plus 5 appels LLM
uv run run.py $S3/<fichier>.parquet --cache <identifiant> <identifiant>   # reprend ce que ces runs ont codé (voir plus bas)
```

| Option | Effet |
|---|---|
| `--resume <identifiant>` | Reprend un run interrompu, sans fichier d'entrée : l'entrée et les options sont relues dans son `run.json` |
| `--runs-dir` | Dossier des runs, sur le S3 ou en local. Défaut : `$S3/runs` |
| `--col-label`, `--col-city` | Noms des colonnes du libellé et de la commune (défaut : `MAG_DEP` et `COM_DEP`) |
| `--nomenclature` | Nomenclature (défaut : `nmcl_magasins_exemples.csv` du S3, avec exemples annotés) |
| `--tiers A B` | *Tiers* (catégories, selon leur origine) de règles regex utilisés : `A` = déduites de la liste annotée, `B` = extensions par analogie, à relire (défaut : les deux) |
| `--no-llm` | Regex seulement ; le reste reste en `pending` |
| `--dry-run` | N'appelle rien, n'écrit rien |
| `--limit N` | Au plus N appels LLM (couples libellé/commune distincts) |
| `--workers N` | Appels LLM en parallèle (défaut 4) |
| `--search-provider` | `searxng` ou `serper` (défaut : `SEARCH_PROVIDER`, sinon `searxng`) |
| `--force-search` / `--no-force-search` | Au moins une recherche web par libellé (**défaut**), ou décision laissée au modèle |
| `--max-searches N` | Nombre maximal de recherches web par enseigne (défaut : 3) |
| `--max-results N` | Nombre maximal de résultats que le modèle peut demander pour une recherche (défaut : 15 ; il en reçoit 5 s'il ne précise rien). Sur l'essai réalisé, Serper n'en renvoie pas plus de 10 |
| `--no-websearch` | Le modèle répond sans outil de recherche (aucun crédit Serper consommé) |
| `--cache X [X …]` | Sorties de runs précédents, données par l'identifiant du run (cherché dans `--runs-dir`) ou par le chemin du fichier `*_coded.parquet` (S3 ou local, jokers permis entre guillemets) : leurs prédictions sont reprises avant la regex et le LLM (voir plus bas) |
| `--cache-methods regex llm` | Méthodes des lignes reprises du cache (défaut : `llm` seulement) |
| `--cache-websearch` | Ne reprend du cache que les réponses du LLM qui ont fait une recherche web |
| `--fail-if-incomplete` | Code retour 3 s'il reste des lignes en attente ou en erreur (0 par défaut) |
| `--summary-dir` | Écrit dans un dossier local l'identifiant du run, les nombres de lignes reprises du cache et codées par regex, et le nombre de couples (libellé, commune) restant à envoyer au LLM (utilisé par Argo) |

Avec `--resume`, seules les options `--workers`, `--limit`, `--dry-run`, `--no-llm`, `--runs-dir`,
`--fail-if-incomplete` et `--summary-dir` sont permises : les autres sont fixées à la création du run.

La colonne `trace_json` donne, pour chaque recherche, la requête et les résultats lus par le modèle
(titre, adresse, extrait). Pour relire les résultats, utiliser l'application d'annotation (section
suivante) : son filtre « À relire en priorité » regroupe notamment `llm_confidence = basse`, `code = 99`
posé par le LLM et `coherence_codes` non vide. Les colonnes de sortie sont
décrites dans la [méthodologie](https://inseefrlab.github.io/codif-shop-types/#sec-pipeline).

### Reprendre un run interrompu

Pendant le run, chaque résultat du LLM est ajouté à un fichier local (`data/cache/<identifiant>.jsonl`),
et tous les 100 résultats, un fichier Parquet est déposé dans `cache/` du dossier du run sur le S3.
Après un Ctrl+C ou un `--limit`, le programme affiche la commande de reprise. Après un crash, on
reprend avec l'identifiant affiché au démarrage du run (c'est aussi le nom de son dossier dans
`runs/`) :

```bash
uv run run.py --resume run_03122026_1015_22_a3f9
```

La reprise relit le cache (S3 et local), ne rappelle le LLM que pour les magasins manquants et les
échecs, puis réécrit la sortie. Quand toutes les lignes ont un code (aucune en attente ni en erreur),
le cache est supprimé : il fait alors doublon avec la sortie. La suppression sur le S3 passe par la
commande `aws`, installée sur le SSP Cloud. Un nouveau run ne réutilise jamais le cache d'un autre
run : pour reprendre des prédictions déjà faites, voir la section suivante.

### Réutiliser les sorties de runs précédents : `--cache`

Pour ne pas reclasser des magasins déjà codés, on donne à `run.py` les sorties de runs précédents,
à la suite de `--cache`, séparées par des espaces. Chacune est soit l'**identifiant du run**
(`run_JJMMAAAA_HHMM_SS_xxxx`, cherché dans `--runs-dir`, donc `$S3/runs` par défaut), soit le
**chemin d'un fichier** `<nom>_coded.parquet`, soit un **motif** entre guillemets :

```bash
uv run run.py $S3/<fichier>.parquet --cache <identifiant1> <identifiant2>                     # réponses du LLM de ces runs
uv run run.py $S3/<fichier>.parquet --cache "$S3/runs/*/*_coded.parquet" --cache-websearch  # tous les runs, avec recherche web seulement
uv run run.py $S3/<fichier>.parquet --cache <identifiant> <chemin> --cache-methods regex llm # tout ce qui a un code
```

Le fichier d'entrée se met avant `--cache` (sinon il serait pris pour un élément de la liste), et
toute la liste va dans un seul `--cache`. Un run interrompu avant d'avoir écrit sa sortie doit
d'abord être repris.

- Chaque couple (libellé, commune) de l'entrée est d'abord cherché dans ces fichiers. S'il y est, la
  ligne reprend la prédiction telle quelle (code, méthode, justification, recherches…) et ne passe ni
  par la regex ni par le LLM. La colonne `cache_source` donne le fichier d'origine, c'est-à-dire la
  sortie du run qui a vraiment produit la prédiction, même si elle a été reprise plusieurs fois de
  cache en cache ; elle est vide pour les lignes codées par le run.
- Par défaut, seules les réponses du LLM sont reprises : les lignes codées par regex repassent par
  les règles actuelles. Les lignes sans code (`error`, `pending`) et celles dont le code n'existe pas
  dans la nomenclature ne sont jamais reprises.
- Si un couple est dans plusieurs fichiers, la prédiction la plus récente gagne. Sa date est celle du
  run qui l'a produite (lue dans le nom du dossier de son fichier d'origine), et non celle du run qui
  l'a recopiée : une prédiction ancienne reprise par un run récent ne passe pas devant une prédiction
  plus récente. Pour un fichier rangé hors d'un dossier de run, c'est sa date de modification.
- Identifiants et jokers sont résolus au lancement, et la liste des fichiers est enregistrée dans `run.json` :
  une reprise (`--resume`) relit exactement les mêmes fichiers.

## Lancer un run avec Argo

[argo/codif-shop-types.yaml](argo/codif-shop-types.yaml) enchaîne trois étapes dans Argo Workflows :

| Étape | Rôle |
|---|---|
| `tests` | Vérifie que l'entrée, ses colonnes et les runs du cache existent, puis lance `pytest --reel` : en cas d'échec, rien d'autre n'est lancé |
| `cache-regex` | Crée le run, reprend les réponses de runs précédents (si demandé), puis applique les regex. Gratuit |
| `llm` | Envoie au LLM, avec recherche web, les lignes restantes de ce run. Sautée s'il n'en reste aucune |

**Installation**, une fois (le code doit être poussé sur GitHub : chaque étape clone le dépôt) :

```bash
# Clés llm.lab et Serper, compte de service S3 : lus dans le .env, où ils doivent tous être remplis, sans
# guillemets. Même commande pour les mettre à jour.
kubectl create secret generic secret-codif-shops --from-env-file=.env --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f argo/codif-shop-types.yaml     # à refaire quand ce fichier change
```

**Lancement** : remplir [argo/parametres.yaml](argo/parametres.yaml) (fichier à coder, cache, tests, modèle…), puis :

```bash
kubectl create -f argo/parametres.yaml     # chaque commande lance un nouveau workflow
```

Les deux fichiers ont des rôles différents, comme la définition d'une fonction et son appel :

| Fichier | Rôle | Commande |
|---|---|---|
| `codif-shop-types.yaml` (`WorkflowTemplate`) | Définit les étapes. L'installer ne lance rien | `kubectl apply`, une fois, puis à chaque modification du fichier |
| `parametres.yaml` (`Workflow`) | Lance un run de ce pipeline, avec ses valeurs | `kubectl create`, à chaque run |

On peut aussi lancer un run sans `parametres.yaml`, depuis l'interface Argo : *Workflow Templates* → `codif-shop-types` → *Submit*, et remplir les champs.

- Le modèle vient du paramètre `model`, pas du `.env`, et le code de la branche `git-branch`.
- `tests: reseau` remplace les tests payants par les tests gratuits, qui ne détectent pas une clé Serper
  refusée (simple alerte) : les magasins seraient alors codés sans résultat web.
- La sortie va dans `$S3/runs/<identifiant>/`, comme pour un run lancé à la main. L'identifiant (`run_id`)
  et les comptes (`n_cache` et `n_regex` en lignes, `n_llm` en couples distincts) s'affichent dans les
  sorties de l'étape `cache-regex`.
- La recherche web passe toujours par Serper.
- S'il reste des lignes en erreur, l'étape `llm` est relancée jusqu'à 3 fois, et ne refait que les lignes
  manquantes. Si elle finit en échec, la sortie existe quand même, avec ces lignes en erreur : on reprend
  le run avec `--resume <identifiant>`.

## Annoter un fichier codé : `annotation.app`

Une petite application web, lancée dans le service, sert à dire pour chaque magasin d'un fichier codé
si le code est **juste**, **faux** ou **douteux**, avec le code attendu et un commentaire. Elle
affiche les entrées, le code choisi, comment il a été choisi (règles regex, justification et
recherches web du LLM), des boutons Google / Google Maps sur « enseigne + commune » et la
nomenclature, avec ses exemples annotés.

```bash
uv run -m annotation.app                                   # puis ouvrir l'adresse affichée
uv run -m annotation.app $S3/runs/<identifiant>/<nom>_coded.parquet --annotateur "Prénom Nom"
```

Ouvrir l'adresse affichée au démarrage, de la forme `https://<service>/proxy/5000/` : elle passe par
le proxy de code-server, et l'application n'écoute que sur la machine (elle n'a pas de mot de
passe). À l'accueil, on choisit un run du S3, on importe un fichier depuis l'ordinateur ou on donne
un chemin.

| Option | Effet |
|---|---|
| `--port` | Port local (défaut 5000) |
| `--annotateur` | Nom enregistré avec chaque annotation (défaut : `GIT_USER_NAME`) ; modifiable dans la page |
| `--runs-dir` | Dossier des runs proposés à l'accueil (défaut : `$S3/runs`) |
| `--nomenclature` | Nomenclature si le run n'a pas de `run.json` (sinon celle du run) |
| `--dossier` | Dossier des annotations locales (défaut : `data/annotations/`) |

- Chaque clic est enregistré tout de suite dans `data/annotations/` (jamais versionné) : rien n'est
  perdu si la page ou le service s'arrête.
- Le S3 n'est écrit que par le bouton « Exporter vers le S3 » :
  `runs/<identifiant>/annotations/annotations_<annotateur>.parquet`, remplacé à chaque export.
  « Télécharger » donne le même contenu en CSV ou en Parquet.
- Dans un nouveau service, « Exporter vers le S3 » propose de récupérer l'export précédent avant de
  le remplacer.
- Pour mesurer la qualité, annoter dans l'ordre du fichier (un échantillon est dans un ordre
  aléatoire) : le « Bilan » ne calcule les taux que sur le début du fichier annoté sans trou.
- Si le jeton S3 expire, les annotations et le téléchargement continuent de fonctionner ; pour
  exporter, renouveler les variables `AWS_*` et relancer l'application.

Un premier jeu d'annotations humaines (300 lignes tirées au hasard, annotées du 4 au 8 décembre 2026)
est sur le S3 : `$S3/runs/run_04122026_1512_18_8d88/annotations/`. Ses résultats sont présentés dans
la méthodologie (section « Résultats de l'annotation humaine »).

Les raccourcis clavier et les conventions de verdict sont dans l'aide de l'application (touche `?`).

## Autres commandes

```bash
# Une seule enseigne, LLM seulement (pas de regex) ; affiche le JSON et la trace des recherches
uv run -m llm.classify "ELECTRO DEPOT" --city 57 [--search-provider serper] [--no-force-search] [--max-searches 3] [--max-results 15] [--nomenclature …]

# Contrôle des règles regex, à relancer après toute modification de rules/rules.py :
# doit afficher 0 FAUX sur la liste annotée ; écrit codes / ambigus / non_codes dans --sortie
uv run -m rules.evaluate_rules data/Liste_Pointsdevente_BDF2026.csv data/liste_magasins_a_coder.csv \
    [--tiers A] [--sortie data/sorties] [--echantillon N] [--voir 623 659]

# Échantillon aléatoire reproductible -> $S3/samples/… (même graine = même échantillon)
uv run -m sampling.draw_sample [--size 100] [--seed 42] [--output fichier.parquet]

# Régénère la nomenclature enrichie (exemples annotés par code) après une mise à jour de la liste annotée
uv run -m llm.nomenclature_exemples [--max 10] [--output fichier.csv] [--reference …] [--nomenclature …]

# Méthodologie : aperçu en local (http://localhost:…), ou rendu dans docs/_site/
quarto preview docs
quarto render docs

# Libellés équivalents qui ont reçu des codes différents, dans un fichier déjà codé
uv run -m common.coherence $S3/runs/<run>/<nom>_coded.parquet [--col-label MAG_DEP] [--col-code code] [--limite 50]

# Test du client llm.lab, sans recherche web
uv run -m llm.client
```

## SearXNG

```bash
curl http://127.0.0.1:8888/healthz   # répond OK s'il tourne
./common/setup_searxng.sh            # relancer (par ex. après un redémarrage du service)
pkill -f searx.webapp                # arrêter
```

Logs dans `~/searxng/searxng.log`, configuration dans `~/searxng/settings.yml`.

Le fichier `.env` contient les clés API : il est exclu par `.gitignore` et ne doit jamais être publié.
