"""
output_cache.py : réutiliser les sorties de runs précédents comme cache (options --cache de run.py).

On donne à run.py une liste de sorties de runs précédents : des identifiants de run
(run_JJMMAAAA_HHMM_SS_xxxx, cherchés dans --runs-dir) ou des fichiers (<nom>_coded.parquet, sur le S3
ou en local, jokers permis). Avant la regex et le LLM, chaque couple (libellé, commune) de l'entrée est cherché dans ces
fichiers : s'il y est, la ligne reprend telle quelle la prédiction trouvée (code, méthode, colonnes
regex_* et llm_*, trace_json…), et ne passe ni par la regex ni par le LLM. La colonne cache_source
de la sortie donne le fichier d'où elle vient.

CHAÎNES DE CACHE : une sortie donnée à --cache peut contenir elle-même des lignes reprises d'un cache
plus ancien (cache_source rempli). On garde alors ce fichier d'origine : cache_source désigne toujours
la sortie du run qui a vraiment produit la prédiction, quel que soit le nombre de reprises.

FILTRES
    methods         méthodes des lignes reprises : ("llm",) par défaut, ("regex", "llm") pour tout
                    reprendre. Les lignes sans code (error, pending) ne sont jamais reprises.
    websearch_only  ne reprend que les réponses du LLM qui ont fait une recherche web
                    (llm_websearch = true) ; sans effet sur les lignes regex.
    Une ligne dont le code n'existe pas dans la nomenclature du run est écartée.
    Une réponse du LLM faite alors qu'une recherche web avait échoué (trace_json contient la clé
    "erreur" : sorties écrites avant que run.py n'abandonne ces couples, par exemple pendant une panne
    de Serper) est toujours écartée, quels que soient les filtres : le couple repart au LLM.

PLUS RÉCENTE D'ABORD : si un couple est dans plusieurs fichiers, la prédiction la plus récente gagne.
    Date d'une prédiction : celle du run de son fichier d'origine (ci-dessus), lue dans le nom du
    dossier (runs/run_JJMMAAAA_HHMM_SS_xxxx/…), sans ouvrir ce fichier ; sinon, celle du fichier donné
    à --cache : date de son run, ou à défaut sa date de modification (S3 ou disque). À date égale, le
    dernier fichier de la liste gagne. Ainsi, une prédiction ancienne recopiée par un run récent ne
    passe pas devant une prédiction plus récente.

Les colonnes du libellé et de la commune sont celles du run (--col-label, --col-city) : chaque
fichier de cache doit les avoir, ainsi que code et method.
"""

from datetime import timezone
from pathlib import Path

from common.run_cache import RUN_ID, date_run, exists, is_s3, list_files, log

WILDCARDS = ("*", "?", "[")
# Clé comme dans run.read_parquet_input : texte sans espaces autour, commune absente -> ""
_KEY = r"""regexp_replace(CAST({col} AS VARCHAR), '^\s+|\s+$', '', 'g')"""


def is_run_id(value: str) -> bool:
    return bool(RUN_ID.match(value.strip().rstrip("/")))


def needs_s3(values: list[str], runs_dir: str) -> bool:
    """Lire ces valeurs de --cache demande-t-il le S3 ? (un identifiant de run est cherché dans runs_dir)"""
    return any(is_s3(v) or (is_run_id(v) and is_s3(runs_dir)) for v in values)


def resolve_files(con, values: list[str], runs_dir: str) -> list[str]:
    """Liste des fichiers de cache, doublons retirés, ordre gardé. Chaque valeur est :
      - un identifiant de run : sa sortie, <runs_dir>/<run_id>/*_coded.parquet ;
      - un motif avec joker : développé ;
      - un chemin de fichier.
    """
    files: list[str] = []
    for pattern in values:
        if is_run_id(pattern):
            run_id = pattern.strip().rstrip("/")
            run_dir = f"{runs_dir.rstrip('/')}/{run_id}"
            found = sorted(list_files(con, f"{run_dir}/*_coded.parquet"))
            if not found:
                if exists(con, f"{run_dir}/run.json"):
                    raise SystemExit(f"Cache : le run {run_id} n'a pas encore de sortie (*_coded.parquet) dans {run_dir}/ : "
                                     f"le reprendre d'abord (uv run run.py --resume {run_id} --runs-dir {runs_dir})")
                raise SystemExit(f"Cache : run {run_id} introuvable dans {runs_dir}/ (vérifier l'identifiant et --runs-dir)")
        elif any(w in pattern for w in WILDCARDS):
            found = sorted(list_files(con, pattern))
            if not found:
                raise SystemExit(f"Cache : aucun fichier ne correspond à {pattern}")
        else:
            if not (exists(con, pattern) if is_s3(pattern) else Path(pattern).is_file()):
                raise SystemExit(f"Cache : fichier introuvable : {pattern}")
            found = [pattern]
        files += [f for f in found if f not in files]
    return files


def check_columns(con, files: list[str], col_label: str, col_city: str) -> set[str]:
    """Vérifie que chaque fichier a les colonnes nécessaires ; renvoie l'union de leurs colonnes."""
    names: dict[str, set[str]] = {f: set() for f in files}
    for file, name in con.execute("SELECT file_name, name FROM parquet_schema(?)", [files]).fetchall():
        names.setdefault(file, set()).add(name)
    required = (col_label, col_city, "code", "method")
    for file, cols in names.items():
        missing = [c for c in required if c not in cols]
        if missing:
            raise SystemExit(f"Cache : {file} n'a pas la/les colonne(s) {', '.join(missing)} "
                             f"(est-ce une sortie de run.py ? colonnes du libellé et de la commune : --col-label, --col-city)")
    return set().union(*names.values())


def path_run_date(path: str) -> str | None:
    """Date du run dont le dossier contient ce fichier ('AAAA-MM-JJ HH:MM:SS'), None hors dossier de run."""
    parts = path.rstrip("/").rsplit("/", 2)
    return date_run(parts[-2]) if len(parts) >= 2 else None


def file_dates(con, files: list[str]) -> dict[str, str]:
    """Date de chaque fichier, triable ('AAAA-MM-JJ HH:MM:SS') : celle de son run, sinon sa date de modification."""
    dates = {f: path_run_date(f) for f in files}
    others = [f for f, d in dates.items() if d is None]
    if others:  # read_blob sans la colonne content : le fichier n'est pas téléchargé
        for name, modified in con.execute("SELECT filename, last_modified FROM read_blob(?)", [others]).fetchall():
            dates[name] = modified.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if modified else ""
    return {f: d or "" for f, d in dates.items()}


def to_text(v) -> str:
    """Valeur d'une colonne -> texte, au format des colonnes ajoutées de run.py (booléens en minuscules)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def load(con, files: list[str], keys: list[tuple[str, str]], col_label: str, col_city: str,
         nomenclature: dict[str, str], columns: list[str], methods=("llm",), websearch_only: bool = False
         ) -> dict[tuple[str, str], dict[str, str]]:
    """Prédictions du cache pour ces couples : {(libellé, commune): {colonne: valeur en texte}}.

    columns : colonnes à renvoyer (les colonnes ajoutées de run.py). coherence_codes est laissé vide
    (recalculé sur la nouvelle sortie), store_type est relu dans la nomenclature, cache_source = fichier
    d'origine de la prédiction (voir CHAÎNES DE CACHE).
    """
    if not files or not keys:
        return {}
    available = check_columns(con, files, col_label, col_city)
    dates = file_dates(con, files)
    # rang : plus récent = plus grand ; à date égale, l'ordre de la liste
    ranked = sorted(range(len(files)), key=lambda i: (dates[files[i]], i))
    con.execute("CREATE OR REPLACE TEMP TABLE _rang AS SELECT unnest(?::VARCHAR[]) AS filename, unnest(?::INTEGER[]) AS rang, "
                "unnest(?::VARCHAR[]) AS date",
                [[files[i] for i in ranked], list(range(len(ranked))), [dates[files[i]] for i in ranked]])
    con.execute("CREATE OR REPLACE TEMP TABLE _cles AS SELECT unnest(?::VARCHAR[]) AS label, unnest(?::VARCHAR[]) AS city",
                [[k[0] for k in keys], [k[1] for k in keys]])
    label_key = _KEY.format(col=f'c."{col_label}"')
    city_key = "coalesce(" + _KEY.format(col=f'c."{col_city}"') + ", '')"
    websearch = ""
    if websearch_only:
        websearch = "AND (c.method <> 'llm' OR c.llm_websearch IS TRUE)" if "llm_websearch" in available \
            else "AND c.method <> 'llm'"
    # fichier d'origine de la prédiction : celui où elle a été produite (chaîne de caches), sinon le fichier lu
    origin = "coalesce(nullif(CAST(c.cache_source AS VARCHAR), ''), c.filename)" if "cache_source" in available else "c.filename"
    source = f"""
        FROM read_parquet(?, union_by_name = true, filename = true) c
        JOIN _rang r ON c.filename = r.filename
        JOIN _cles k ON {label_key} = k.label AND {city_key} = k.city"""
    # réponse dégradée : recherche web en échec (clé "erreur" de trace_json ; un "erreur" cité dans un extrait est
    # échappé en \"erreur\" et ne compte pas)
    degraded = ("""c.method = 'llm' AND coalesce(CAST(c.trace_json AS VARCHAR) LIKE '%"erreur":%', false)"""
                if "trace_json" in available else "false")
    base = "WHERE list_contains(?, CAST(c.method AS VARCHAR)) AND coalesce(CAST(c.code AS VARCHAR), '') <> ''"
    where = f"""
        {base} {websearch} AND NOT ({degraded})"""
    codes, wanted = list(nomenclature), list(methods)
    known = "list_contains(?, CAST(c.code AS VARCHAR))"
    try:
        n_unknown = con.execute(f"SELECT count(DISTINCT (k.label, k.city)) {source} {where} AND NOT {known}",
                                [files, wanted, codes]).fetchone()[0]
        # date de chaque fichier d'origine, lue dans son chemin (date_run) : le fichier n'a pas à exister encore
        origins = [r[0] for r in con.execute(f"SELECT DISTINCT {origin} {source} {where} AND {known}", [files, wanted, codes]).fetchall()]
        con.execute("CREATE OR REPLACE TEMP TABLE _origines AS SELECT unnest(?::VARCHAR[]) AS origin, unnest(?::VARCHAR[]) AS date",
                    [origins, [path_run_date(o) for o in origins]])
        selected = [c for c in columns if c in available and c not in ("coherence_codes", "store_type", "cache_source")]
        cur = con.execute(f"""
            SELECT k.label AS __label, k.city AS __city, {origin} AS __origin,
                   {", ".join(f'c."{c}"' for c in selected)}
            {source}
            LEFT JOIN _origines o ON o.origin = {origin}
            {where} AND {known}
            QUALIFY row_number() OVER (PARTITION BY k.label, k.city ORDER BY coalesce(o.date, r.date) DESC, r.rang DESC) = 1
        """, [files, wanted, codes])
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
        degraded_keys = set(con.execute(f"SELECT DISTINCT k.label, k.city {source} {base} AND {degraded}",
                                        [files, wanted]).fetchall())
    finally:
        for table in ("_rang", "_cles", "_origines"):
            con.execute(f"DROP TABLE IF EXISTS {table}")

    found = {}
    for row in rows:
        values = {c: to_text(row.get(c)) for c in columns}
        values["store_type"] = nomenclature[values["code"]]
        values["coherence_codes"] = ""
        values["cache_source"] = row["__origin"]
        found[(row["__label"], row["__city"])] = values
    if n_unknown:
        log(f"  cache : {n_unknown} couple(s) dont une prédiction a un code absent de la nomenclature (prédiction écartée)")
    n_degraded = len(degraded_keys - set(found))
    if n_degraded:
        log(f"  cache : {n_degraded} couple(s) dont la réponse du LLM a été faite malgré une recherche web en échec "
            "(réponse écartée : ils repartent au LLM)")
    return found
