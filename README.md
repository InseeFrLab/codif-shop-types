# Classification des lieux d'achat (Budget de famille)

Code les lieux d'achat déclarés dans l'enquête Budget de famille (un libellé et une commune) dans la
nomenclature des types de magasins de la BdF. Un run (`run.py`) enchaîne :

1. **cache** (facultatif) : les couples (libellé, commune) déjà codés par des runs précédents reprennent
   leur code ;
2. **règles regex** : elles codent les libellés sans ambiguïté, y compris en `99` (« Commerce sans
   précision ») ceux qui ne désignent pas un lieu d'achat (`A DOMICILE`, `VIREMENT`…) ;
3. **LLM de llm.lab** (SSP Cloud) avec un outil de **recherche web** (Serper, ou SearXNG en local) : le
   modèle fait au moins une recherche (par défaut), en choisit le nombre de résultats (5 par défaut,
   10 au plus) et peut chercher à nouveau, 3 fois au plus par défaut.

Le prompt du LLM est versionné dans **Langfuse**, qui garde aussi la trace de chaque magasin envoyé au
LLM : ce que le modèle a lu, ce qu'il a cherché sur le web, et ce qu'il a répondu (voir plus bas).

En production, le pipeline Argo enchaîne tests, cache et regex, puis LLM (voir plus bas).

📖 Données, fonctionnement du pipeline, hypothèses et points techniques : la
**[méthodologie](https://inseefrlab.github.io/codif-shop-types/)**, publiée à chaque push sur `main`
(source : [docs/methodologie.qmd](docs/methodologie.qmd)). Schéma du processus :
[docs/processus.svg](docs/processus.svg).

## Installation

```bash
uv sync                    # dépendances (Python 3.10+)
cp .env.example .env       # puis remplir les clés llm.lab, Langfuse et Serper (Serper : obligatoire pour les tests et pour Argo)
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
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | Clés du projet Langfuse et adresse du service (`https://langfuse.lab.sspcloud.fr`) : prompt et traces |
| `AWS_ENDPOINT_URL`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Adresse du S3 (`https://minio.lab.sspcloud.fr`) et compte de service, pour Argo. Dans un service du SSP Cloud, les variables `AWS_*` du service sont prioritaires |

Les données sont lues sur le S3 (`s3://projet-budget-famille/data/shop-types-classification/`) avec
les variables `AWS_*` du SSP Cloud. Toute exécution, même `--dry-run`, lit la nomenclature sur le S3
(sauf avec `--nomenclature <fichier local>`).

## Tester avant un run

```bash
uv run pytest --reel     # avant chaque run : identifiants, S3, Langfuse, llm.lab, Serper, puis un petit run complet (PAYANT)
uv run pytest --reseau   # les mêmes accès, sans appel payant (une clé Serper refusée n'y donne qu'une alerte)
uv run pytest            # hors réseau : configuration, et pipeline avec un faux LLM
```

À lancer depuis la racine du dépôt. Ce que vérifie chaque test est décrit dans
[test/liste_des_tests.md](test/liste_des_tests.md).

- `--reel` envoie environ 5 magasins au LLM et fait 6 à 16 recherches Serper. Des plafonds arrêtent les
  tests à 10 magasins, 40 appels au modèle (hors nouvel essai automatique d'un appel en échec) ou 20
  recherches. Les recherches sont comptées par tentative : une recherche retentée après une panne
  passagère de Serper compte plusieurs fois, et un Serper instable peut atteindre le plafond.
- Les tests gratuits passent en premier. Quand un test échoue, ceux qui en dépendent sont sautés : si le
  jeton S3 a expiré, par exemple, aucun appel payant n'est fait.
- Les fichiers de test sont écrits dans `$S3/tests/<identifiant>/`, supprimé à la fin, même après un
  échec ou un Ctrl+C.
- Le bilan final donne les dépenses (magasins envoyés au LLM, appels au modèle, tokens, recherches Serper),
  leur détail par test, le crédit Serper au début et à la fin, et les alertes, qui ne sont pas des échecs.
- Seul Serper est testé, pas SearXNG : lancer ensuite le run avec `--search-provider serper`.

## Coder un fichier : `run.py`

L'entrée est un fichier **Parquet** (sur le S3 ou en local), avec une colonne pour le libellé
(`MAG_DEP` par défaut) et une pour la commune (`COM_DEP`). Les fichiers à coder de l'enquête sont
dans `$S3/real-inputs/`, un par vague (le premier : `table_magasins_a_codif.parquet`). Chaque run reçoit un identifiant
(`run_JJMMAAAA_HHMM_SS_xxxx`, affiché au démarrage) et un dossier `$S3/runs/<identifiant>/` qui
contient :
- `run.json` : l'entrée et les options du run ;
- `<nom>_coded.parquet` : la sortie, avec les colonnes d'entrée (et leur type) plus les colonnes de codage ;
- `cache/` : les résultats du LLM, sauvegardés tous les 100 magasins, le temps du run (voir plus bas) ;
- `metrics.json` : ce que le run a consommé (temps, appels au modèle, tokens, recherches), cumulé sur
  ses reprises.

```bash
S3=s3://projet-budget-famille/data/shop-types-classification
uv run run.py $S3/real-inputs/table_magasins_a_codif.parquet --dry-run   # comptes et appels LLM prévus, sans rien appeler
uv run run.py $S3/real-inputs/table_magasins_a_codif.parquet             # nouveau run -> $S3/runs/<identifiant>/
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
| `--max-results N` | Nombre maximal de résultats que le modèle peut demander pour une recherche (défaut : 10, le maximum que renvoie Serper ; il en reçoit 5 s'il ne précise rien) |
| `--no-websearch` | Le modèle répond sans outil de recherche (aucun crédit Serper consommé) |
| `--prompt-source` | `langfuse` (**défaut**) : prompt versionné dans Langfuse ; `fichier` : copie locale `llm/prompts/classification.txt` |
| `--prompt-label`, `--prompt-version N` | Version Langfuse du prompt : par son étiquette (défaut : `production`) ou par son numéro |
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
posé par le LLM et `coherence_codes` non vide. Pour voir tout ce qui a mené à une réponse du LLM
(messages, recherches, résultats lus), la colonne `llm_trace_url` ouvre sa trace dans Langfuse (voir
plus bas). Les colonnes de sortie sont
décrites dans la [méthodologie](https://inseefrlab.github.io/codif-shop-types/#sec-pipeline).

### Reprendre un run interrompu

Les réponses du LLM sont mises en cache au fil du run (en local, et tous les 100 sur le S3). Après un
Ctrl+C ou un `--limit`, le programme affiche la commande de reprise ; après un crash, on reprend avec
l'identifiant affiché au démarrage (c'est aussi le nom du dossier du run) :

```bash
uv run run.py --resume run_03122026_1015_22_a3f9
```

Seuls les magasins manquants et les échecs repartent au LLM, y compris ceux abandonnés sur une panne
de la recherche web (voir plus bas). Le cache est supprimé quand toutes les lignes ont un code. Un
nouveau run ne réutilise jamais le cache d'un autre run : voir `--cache`.
Détails : [méthodologie, « Cache et reprise »](https://inseefrlab.github.io/codif-shop-types/#sec-cache).

### Réutiliser les sorties de runs précédents : `--cache`

Pour ne pas reclasser des magasins déjà codés, on donne à `--cache` des sorties de runs précédents :
**identifiants de runs** (cherchés dans `--runs-dir`), **chemins** de fichiers `<nom>_coded.parquet`
ou **motifs** entre guillemets.

```bash
uv run run.py $S3/<fichier>.parquet --cache <identifiant1> <identifiant2>                     # réponses du LLM de ces runs
uv run run.py $S3/<fichier>.parquet --cache "$S3/runs/*/*_coded.parquet" --cache-websearch  # tous les runs, avec recherche web seulement
uv run run.py $S3/<fichier>.parquet --cache <identifiant> <chemin> --cache-methods regex llm # tout ce qui a un code
```

Le fichier d'entrée se met avant `--cache` (sinon il serait pris pour un élément de la liste), et
toute la liste va dans un seul `--cache`. Un run interrompu avant d'avoir écrit sa sortie doit
d'abord être repris.

- Un couple trouvé reprend la prédiction telle quelle (colonne `cache_source` : sortie d'origine), sans
  regex ni LLM. Par défaut, seules les réponses du LLM sont reprises.
- Si un couple est dans plusieurs fichiers, la prédiction la plus récente gagne.
- La liste des fichiers est figée dans `run.json` : une reprise relit les mêmes.
- Une réponse du LLM faite malgré une recherche web en échec n'est jamais reprise, quels que soient
  `--cache-methods` et `--cache-websearch` : le couple repart au LLM. Il n'y en a que dans des sorties
  produites par une version antérieure du pipeline, pendant une panne de Serper.

Règles complètes : [méthodologie, « Réutiliser les sorties de runs précédents »](https://inseefrlab.github.io/codif-shop-types/#sec-cache-sorties).

### Panne de la recherche web

Serper a des pannes de temps en temps (sa [page d'état](https://serper.betteruptime.com/) en liste
plusieurs par mois). Un magasin n'est jamais codé sans les résultats de recherche que le modèle a
demandés : une recherche en échec est retentée deux fois (après 2 s puis 10 s) si la panne semble
passagère, puis le magasin est abandonné, en `error`, sans code, avec « Recherche web indisponible
(serper) : … » dans la colonne `error`. Après 5 magasins abandonnés d'affilée, ou dès une erreur
définitive (crédit épuisé, clé refusée), la passe LLM s'arrête : le journal affiche « RECHERCHE WEB
INDISPONIBLE », les magasins pas encore lancés restent en `pending` (« Non traité : passe LLM
arrêtée… ») et le run est incomplet.

Ces lignes sont refaites à la reprise. Dans Argo, il suffit d'attendre les relances de l'étape `llm`
(environ 1 h 15, voir plus bas) ; après une panne plus longue, une fois le service rétabli, reprendre
le run avec `--resume <identifiant>` en local, ou lancer un nouveau workflow avec
`cache: <identifiant>`. Sur une erreur définitive, vérifier d'abord le crédit et la clé Serper. Une
sortie ancienne qui contient des réponses faites malgré une recherche en échec se répare par un
nouveau run avec `--cache <identifiant>` (voir plus haut). Détails :
[méthodologie, « Panne du fournisseur de recherche »](https://inseefrlab.github.io/codif-shop-types/#sec-panne-recherche).

## Langfuse : prompt versionné et traces

[Langfuse](https://langfuse.lab.sspcloud.fr) (projet des clés `LANGFUSE_*`) sert à deux choses.

- **Versionner le prompt.** Le prompt `classification` se modifie dans Langfuse (*Prompts* →
  `classification` → *New version*), qui numérote chaque version. Un run utilise la version qui porte
  l'étiquette `production` et note son numéro dans `run.json` (une reprise utilise la même) et dans la
  colonne `llm_prompt_version`. Le texte contient les variables `{{nomenclature}}`, `{{libelle}}`,
  `{{ville}}`… ; sa *config* contient les consignes de recherche. Pour essayer une version sans
  toucher aux runs de production, lui donner une autre étiquette (par exemple `essai`) et lancer le run
  avec `--prompt-label essai` ; une fois la version adoptée, lui donner l'étiquette `production`.
- **Relire chaque décision.** Chaque couple (libellé, commune) envoyé au LLM est une trace : le prompt
  complet, chaque appel au modèle (demande de recherche, tokens, durée), chaque recherche (requête,
  nombre de résultats, texte exact renvoyé au modèle) et la réponse. Les traces d'un run forment une
  session nommée par l'identifiant du run : menu *Tracing → Sessions*, ou filtre *Session ID* de la
  page *Traces*. La colonne `llm_trace_url` de la sortie mène à la trace de la ligne. Les lignes codées
  par regex ou reprises avec `--cache` n'ont pas de trace ; `llm.classify` affiche le lien de la sienne.

La copie locale du prompt (`llm/prompts/classification.txt` et `classification.config.json`) est
versionnée par git : elle sert de secours (`--prompt-source fichier`) et aux tests hors réseau.

```bash
uv run -m llm.prompt tirer                # version production de Langfuse -> copie locale (puis git diff, commit)
uv run -m llm.prompt tirer --version 3    # une version précise
uv run -m llm.prompt publier -m "…"       # copie locale -> nouvelle version, étiquetée production (premier envoi) ; affiche le projet et le lien
```

Après une modification faite dans Langfuse, `tirer` puis commiter la copie locale, pour que git garde
l'historique.

Les traces des tests `--reel` sont dans l'environnement `tests` de Langfuse, les autres dans
l'environnement par défaut (sélecteur en haut des pages de l'interface). En local,
`LANGFUSE_TRACING_ENABLED=false` coupe les traces et `LANGFUSE_SAMPLE_RATE=0.2` n'en garde qu'une sur
cinq ; le pipeline Argo ne lit pas ces deux variables et trace tous les couples.

## Lancer un run avec Argo

[argo/codif-shop-types.yaml](argo/codif-shop-types.yaml) enchaîne trois étapes dans Argo Workflows :

| Étape | Rôle |
|---|---|
| `tests` | Vérifie que l'entrée, ses colonnes, les runs du cache et le prompt demandé existent, puis lance `pytest --reel` : en cas d'échec, rien d'autre n'est lancé |
| `cache-regex` | Crée le run, où il fixe la version du prompt, reprend les réponses de runs précédents (si demandé), puis applique les regex. Gratuit |
| `llm` | Envoie au LLM, avec recherche web, les lignes restantes de ce run. Sautée s'il n'en reste aucune |

**Installation**, une fois (le code doit être poussé sur GitHub : chaque étape clone le dépôt) :

```bash
# Clés llm.lab, Langfuse et Serper, compte de service S3 : lus dans le .env, où ils doivent tous être
# remplis, sans guillemets.
kubectl create secret generic secret-codif-shops --from-env-file=.env
kubectl apply -f argo/codif-shop-types.yaml     # à refaire quand ce fichier change
```

Après une modification du `.env`, supprimer le secret puis le recréer (`create` refuse un secret qui
existe déjà) :

```bash
kubectl delete secret secret-codif-shops
kubectl create secret generic secret-codif-shops --from-env-file=.env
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

Les deux commandes envoient un fichier au cluster, mais ne font pas la même chose :

- `kubectl apply` **installe ou met à jour** un objet qui a un nom fixe. Le modèle s'appelle toujours
  `codif-shop-types` : le premier `apply` le crée, les suivants le remplacent par la nouvelle version.
  On peut le relancer sans risque.
- `kubectl create` **crée un nouvel objet** à chaque appel. `parametres.yaml` n'a pas de nom fixe mais
  un préfixe (`generateName: codif-shop-types-`). Kubernetes y ajoute un suffixe au hasard
  (`codif-shop-types-h8bhm`), donc chaque `create` lance un nouveau workflow. `apply` refuse un tel
  fichier, car il ne saurait pas quel objet mettre à jour.

On peut aussi lancer un run sans `parametres.yaml`, depuis l'interface Argo : *Workflow Templates* → `codif-shop-types` → *Submit*, et remplir les champs.

- Le modèle vient du paramètre `model`, pas du `.env`, et le code de la branche `git-branch`.
- Le prompt vient de Langfuse (`prompt-label`, ou `prompt-version`) : pour le changer, il suffit de
  déplacer l'étiquette `production` dans Langfuse, sans pousser de code. `prompt-source: fichier` prend
  la copie locale de la branche.
- `tests: reseau` remplace les tests payants par les tests gratuits, qui ne détectent pas une clé Serper
  refusée (simple alerte) : l'étape `llm` s'arrêterait alors dès les premiers magasins, sans rien
  coder, et de même à chacune de ses relances.
- La sortie va dans `$S3/runs/<identifiant>/`, comme pour un run lancé à la main. L'identifiant (`run_id`)
  et les comptes (`n_cache` et `n_regex` en lignes, `n_llm` en couples distincts) s'affichent dans les
  sorties de l'étape `cache-regex`.
- La recherche web passe toujours par Serper.
- S'il reste des lignes en erreur ou en attente, l'étape `llm` est relancée jusqu'à 4 fois, après 5,
  10, 20 puis 40 min (environ 1 h 15 en tout), et ne refait que ces lignes. Ce délai couvre une courte
  panne de la recherche web (voir plus haut) ; les autres erreurs (du LLM, par exemple) puisent dans
  les mêmes 4 relances.
- Si l'étape `llm` finit en échec, la sortie existe quand même, avec ces lignes en erreur ou en
  attente. Le modèle Argo ne sait pas reprendre un run existant : on reprend le run en local avec
  `--resume <identifiant>`, ou on lance un nouveau workflow avec `cache: <identifiant>` (ses lignes
  sans code repartent au LLM). Ne pas utiliser *Retry* sur l'ancien workflow, qui relancerait le code
  de l'époque, ni *Resubmit*, qui referait tout le run et repaierait chaque magasin.

## Annoter un fichier codé : `annotation.app`

Une petite application web, lancée dans le service, sert à dire pour chaque magasin d'un fichier codé
si le code est **juste**, **faux** ou **douteux**, avec le code attendu et un commentaire
([méthodologie](https://inseefrlab.github.io/codif-shop-types/#sec-annotation)).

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
- Pour mesurer la qualité, annoter dans l'ordre du fichier : le « Bilan » ne calcule les taux que sur
  le début du fichier annoté sans trou.
- Si le jeton S3 expire, l'annotation continue ; pour exporter, renouveler les variables `AWS_*` et
  relancer l'application.

Un premier jeu d'annotations humaines (300 lignes tirées au hasard, annotées du 4 au 8 décembre 2026)
est sur le S3 : `$S3/runs/run_04122026_1512_18_8d88/annotations/`. La méthodologie (section
« Résultats de l'annotation humaine ») donne les résultats du pipeline actuel sur cet échantillon,
et les limites de cette annotation, qui en font des ordres de grandeur.

Les raccourcis clavier et les conventions de verdict sont dans l'aide de l'application (touche `?`).

## Évaluer un run sur l'échantillon annoté : `evaluate/rapport.qmd`

Pour mesurer un nouveau run sans réannoter, il faut d'abord recoder le même échantillon que le jeu
d'annotations ci-dessus : son chemin est l'`input` du `run.json` du run annoté. Ensuite, renseigner
l'identifiant du nouveau run en haut de `evaluate/rapport.qmd` (`RUN_ID`, et `RUNS_DIR` pour un run
local), puis :

```bash
quarto render evaluate/rapport.qmd    # -> evaluate/rapport.html (un seul fichier, jamais versionné)
```

Le rapport joint la sortie du run à l'annotation sur `ID`. Il donne :

- l'accuracy, avec et sans les lignes « doute » : code exact, niveaux 1 et 2, par méthode et par
  confiance du LLM ;
- la distribution des codes annotés et prédits : graphiques, plus gros écarts et
  confusions fréquentes ;
- un tirage d'erreurs présentées en cartes (`N_ERREURS`, `GRAINE`).

Il tourne avec le Python du système (pas `uv run`), qui a déjà Jupyter, pandas et matplotlib. Il
ne fait que lire le S3. Sans modification, il évalue le run annoté lui-même : cela sert de contrôle.

## Autres commandes

```bash
# Une seule enseigne, LLM seulement (pas de regex) ; affiche le JSON, la trace des recherches et le lien de la trace Langfuse
uv run -m llm.classify "ELECTRO DEPOT" --city 57 [--search-provider serper] [--no-force-search] [--max-searches 3] [--max-results 10] [--nomenclature …] \
    [--prompt-source fichier | --prompt-label essai | --prompt-version 3]

# Contrôle des règles regex, à relancer après toute modification de rules/rules.py :
# doit afficher 0 FAUX sur la liste annotée ; écrit codes / ambigus / non_codes dans --sortie
uv run -m rules.evaluate_rules $S3/Liste_Pointsdevente_BDF2026.csv $S3/real-inputs/table_magasins_a_codif.parquet \
    [--tiers A] [--sortie data/sorties] [--echantillon N] [--voir 623 659]

# Échantillon aléatoire reproductible d'un fichier à coder -> $S3/samples/… (même fichier et même graine = même échantillon)
uv run -m sampling.draw_sample [--size 100] [--seed 42] [--input $S3/real-inputs/<fichier>.parquet] [--output fichier.parquet]

# Régénère la nomenclature enrichie (exemples annotés par code) après une mise à jour de la liste annotée
uv run -m llm.nomenclature_exemples [--max 10] [--output fichier.csv] [--reference …] [--nomenclature …]

# Méthodologie : aperçu en local (http://localhost:…), ou rendu dans docs/_site/
quarto preview docs
quarto render docs

# Présentation de 5 minutes (diapositives, non publiée) : aperçu, ou rendu en un seul fichier HTML
quarto preview docs/presentation-harnais
quarto render docs/presentation-harnais     # -> docs/presentation-harnais/index.html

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
