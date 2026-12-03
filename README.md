# Classification des lieux d'achat (Budget de famille)

Code les lieux d'achat déclarés dans l'enquête Budget de famille (un libellé et une commune) dans la
nomenclature des types de magasins de la BdF :

1. des **règles regex** codent les libellés sans ambiguïté, y compris en `99` (« Commerce sans précision »)
   ceux qui ne désignent pas un lieu d'achat (`A DOMICILE`, `VIREMENT`…) ;
2. les autres libellés sont classés par un **LLM de llm.lab** (SSP Cloud), auquel on ajoute un outil de
   **recherche web** (SearXNG en local, ou l'API Serper) par function calling.

```
libellé + commune ─► regex ─► code ? ──oui──────────────────────────────► sortie
                                │ non (ambigu / aucune)                     ▲
                                └─► LLM llm.lab ⇄ web_search ─► JSON validé ─┘
```

📖 Données, fonctionnement du pipeline, hypothèses et points techniques : la
**[méthodologie](https://inseefrlab.github.io/codif-shop-types/)**, publiée à chaque push sur `main`
(source : [docs/methodologie.qmd](docs/methodologie.qmd)). Schéma du processus :
[docs/processus.svg](docs/processus.svg).

## Installation

```bash
uv sync                    # dépendances (Python 3.10+)
cp .env.example .env       # puis remplir la clé llm.lab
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

Les données sont lues sur le S3 (`s3://projet-budget-famille/data/shop-types-classification/`) avec
les variables `AWS_*` du SSP Cloud. Toute exécution, même `--dry-run`, lit la nomenclature sur le S3
(sauf avec `--nomenclature <fichier local>`).

## Coder un fichier : `run.py`

L'entrée est un fichier **Parquet** (sur le S3 ou en local), avec une colonne pour le libellé
(`MAG_DEP` par défaut) et une pour la commune (`COM_DEP`). Chaque run reçoit un identifiant
(`run_JJMMAAAA_HHMM_SS_xxxx`, affiché au démarrage) et un dossier `$S3/runs/<identifiant>/` qui
contient :
- `run.json` : l'entrée et les options du run ;
- `<nom>_coded.parquet` : la sortie, avec les colonnes d'entrée (et leur type) plus les colonnes de codage ;
- `cache/` : les résultats du LLM, sauvegardés tous les 100 magasins, le temps du run (voir plus bas).

```bash
S3=s3://projet-budget-famille/data/shop-types-classification
uv run run.py $S3/samples/<échantillon>.parquet --dry-run    # comptes et appels LLM prévus, sans rien appeler
uv run run.py $S3/samples/<échantillon>.parquet              # nouveau run -> $S3/runs/<identifiant>/
uv run run.py --resume <identifiant>                          # reprendre un run interrompu
uv run run.py data/shops.parquet --limit 5 --runs-dir data/runs   # essai local, au plus 5 appels LLM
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
| `--no-websearch` | Le modèle répond sans outil de recherche (aucun crédit Serper consommé) |

Avec `--resume`, seules les options `--workers`, `--limit`, `--dry-run`, `--no-llm` et `--runs-dir`
sont permises : les autres sont fixées à la création du run.

La colonne `trace_json` donne, pour chaque recherche, la requête et les résultats lus par le modèle
(titre, adresse, extrait). Pour relire les résultats, commencer
par `llm_confidence = basse`, `code = 99` et `coherence_codes` non vide. Les colonnes de sortie sont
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
run.

## Autres commandes

```bash
# Une seule enseigne, LLM seulement (pas de regex) ; affiche le JSON et la trace des recherches
uv run -m llm.classify "ELECTRO DEPOT" --city 57 [--search-provider serper] [--no-force-search] [--nomenclature …]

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
