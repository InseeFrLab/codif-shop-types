"""
run.py : point d'entrée. Code les enseignes d'un fichier Parquet dans la nomenclature de magasins.

PRINCIPE
    Pour chaque ligne (libellé d'enseigne + commune) :
      0. avec --cache, le couple (libellé, commune) est d'abord cherché dans des sorties de runs
         précédents (common/output_cache.py) : s'il y est, la ligne reprend leur prédiction la plus
         récente telle quelle et ne passe ni par la regex ni par le LLM ;
      1. les règles regex (rules.py) essaient de coder le libellé :
           - "code"       : le code est posé par la regex, sans LLM (y compris 99 quand le
                            libellé n'est pas une enseigne : A DOMICILE, VIREMENT...) ;
           - "ambigu"     : des règles se contredisent  } -> envoyés au LLM
           - "aucune"     : aucune règle ne matche      }    (classification.py, avec recherche web)
      2. le LLM classe les couples (libellé, commune) restants. Chaque résultat est écrit dans un
         cache local (data/cache/<run_id>.jsonl), et tous les 100 résultats dans un checkpoint
         Parquet du dossier du run (voir common/run_cache.py). La nomenclature est lue sur le S3,
         une fois par run.
    Chaque run a un identifiant (run_JJMMAAAA_HHMM_SS_xxxx) et un dossier <runs-dir>/<run_id>/ :
    run.json (paramètres), cache/ (checkpoints), metrics.json (temps et tokens consommés, cumulés sur
    les sessions du run) et <nom>_coded.parquet (sortie). Le Parquet de
    sortie reprend toutes les colonnes d'entrée (avec leur type), plus les colonnes ci-dessous.
    Un run complet (aucune ligne en attente ni en erreur) supprime son cache, qui fait alors doublon
    avec la sortie. Sinon, le cache est gardé et le run se reprend avec --resume <run_id>.
    Panne du fournisseur de recherche : le couple est abandonné (ligne en erreur, refaite à la reprise),
    et après ARRET_RECHERCHE couples abandonnés d'affilée (ou dès une erreur définitive : crédits, clé)
    la passe LLM s'arrête ; les lignes non lancées restent en attente (voir Disjoncteur).

COLONNES AJOUTÉES
    code, store_type         code de la nomenclature et son libellé
    method                   qui a posé le code : regex | llm | error (échec du LLM, ou recherche web
                             indisponible : couple abandonné) | pending (pas traité)
    cache_source             ligne reprise du cache (--cache) : sortie du run qui a produit la prédiction
                             (l'origine, même après plusieurs reprises) ; vide si codée par ce run
    regex_status             résultat de la passe regex : code | ambigu | aucune
    regex_rules, regex_tier  règles gagnantes (ex. 412-03A) et leur tier (A = déduit de la liste annotée,
                             B = extension à relire)
    regex_candidate_codes    codes en conflit pour un libellé ambigu (ex. 411,413)
    llm_model, llm_search_provider
    llm_websearch            true/false : le modèle a-t-il cherché sur le web ?
    llm_search_count, llm_queries, llm_justification, llm_tokens
    llm_calls                nombre d'appels au modèle pour ce couple
    llm_prompt_tokens, llm_completion_tokens   tokens du prompt et de la réponse (llm_tokens = total)
    llm_duration_s           durée totale du classement du couple, en secondes, dont
    llm_inference_s          l'attente du modèle (file d'attente de llm.lab comprise) et
    llm_search_s             l'attente des recherches web
    llm_confidence           haute | moyenne | basse : confiance déclarée par le modèle (basse = à relire)
    llm_prompt_version       version Langfuse du prompt utilisé (vide avec --prompt-source fichier)
    llm_trace_url            lien vers la trace Langfuse du couple : contexte complet de la décision
                             (vide si Langfuse n'est pas configuré)
    error                    message d'erreur si le LLM a échoué ; « Recherche web indisponible (…) : … » si le
                             fournisseur de recherche n'a pas pu répondre (couple abandonné, sans code) ;
                             « Non traité : passe LLM arrêtée… » pour une ligne en attente parce que la
                             passe s'est arrêtée sur une panne de la recherche
    coherence_codes          codes divergents du groupe de libellés équivalents (ex. 129,323), vide si
                             cohérent (voir common/coherence.py) : lignes à relire
    trace_json               détail complet des recherches web (requête, moteurs, résultats avec
                             titre, URL et extrait)

UTILISATION
    Entrée : un Parquet, s3:// ou local, avec une colonne libellé (MAG_DEP par défaut) et une
    colonne commune (COM_DEP par défaut). Dossier des runs par défaut : <S3>/runs.
    S3=s3://projet-budget-famille/data/shop-types-classification
    uv run run.py $S3/samples/<échantillon>.parquet --dry-run    # compte les appels LLM, sans en faire
    uv run run.py $S3/samples/<échantillon>.parquet              # nouveau run -> $S3/runs/<run_id>/
    uv run run.py --resume <run_id>                               # reprend un run interrompu
    uv run run.py data/shops.parquet --limit 5 --runs-dir data/runs   # essai local, au plus 5 appels LLM
    uv run run.py $S3/<fichier>.parquet --cache <run_id> <run_id>               # reprend les réponses LLM de ces runs
    uv run run.py $S3/<fichier>.parquet --cache "$S3/runs/*/*_coded.parquet"   # … ou de tous les runs
    En deux temps (pipeline Argo, argo/codif-shop-types.yaml) : --no-llm crée le run avec le cache et les
    regex seulement, puis --resume n'envoie au LLM que les lignes restées en attente.

PROMPT : par défaut, la version de Langfuse qui porte l'étiquette production (llm/prompt.py) ; son numéro
    est noté dans run.json et une reprise utilise la même. --prompt-source fichier : copie locale.

PRÉREQUIS pour les appels LLM : .env rempli (LLM_LAB_*, et LANGFUSE_* pour le prompt et les traces), et
    fournisseur de recherche disponible (SearXNG lancé via ./common/setup_searxng.sh, ou SERPER_API_KEY renseignée).
"""

import argparse
import collections
import json
import os
import signal
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

import duckdb

import rules
from common import output_cache
from common.coherence import colonne_coherence, groupes_divergents, resume
from common.paths import DATA_DIR
from common.run_cache import (RunCache, delete_cache, has_cache, is_s3, load_cache, new_run_id, read_metrics, read_run_info,
                              write_metrics, write_run_info)
from common.s3 import S3_DIR, connect
from common.search_providers import PROVIDERS, STATUTS, check_provider, resolve_provider
from llm import tracage
from llm.classification import DEFAULT_NOMENCLATURE, classify_with_llm, load_examples, load_nomenclature
from llm.prompt import ETIQUETTE, SOURCES, Prompt, charger
from llm.websearch import MAX_RESULTS, MAX_SEARCHES, positive_int

ADDED_COLUMNS = [
    "code", "store_type", "method", "cache_source",
    "regex_status", "regex_rules", "regex_tier", "regex_candidate_codes",
    "llm_model", "llm_search_provider", "llm_websearch", "llm_search_count", "llm_queries",
    "llm_justification", "llm_confidence", "llm_tokens",
    "llm_calls", "llm_prompt_tokens", "llm_completion_tokens", "llm_duration_s", "llm_inference_s", "llm_search_s",
    "llm_prompt_version", "llm_trace_url",
    "error", "coherence_codes", "trace_json",
]
# Colonnes ajoutées typées (les autres sont du texte) ; vides -> null
INT_COLUMNS = ("llm_search_count", "llm_tokens", "llm_calls", "llm_prompt_tokens", "llm_completion_tokens",
               "llm_prompt_version")
FLOAT_COLUMNS = ("llm_duration_s", "llm_inference_s", "llm_search_s")
# Options fixées à la création du run (enregistrées dans run.json, interdites avec --resume).
RUN_OPTIONS = {"col_label": "MAG_DEP", "col_city": "COM_DEP", "nomenclature": DEFAULT_NOMENCLATURE,
               "tiers": ["A", "B"], "search_provider": None, "force_search": True, "no_websearch": False,
               "max_searches": MAX_SEARCHES, "max_results": MAX_RESULTS,
               "cache": None, "cache_methods": ["llm"], "cache_websearch": False,
               "prompt_source": "langfuse", "prompt_label": ETIQUETTE, "prompt_version": None}

EXIT_INCOMPLETE = 3  # code retour de --fail-if-incomplete (1 : erreur, 2 : mauvaise option, par argparse)
ARRET_RECHERCHE = 5  # couples abandonnés d'affilée (recherche web indisponible) qui arrêtent la passe LLM
NON_TRAITE = "Non traité : passe LLM arrêtée (recherche web indisponible)"  # colonne error des lignes non lancées


# --------------------------------------------------------------------------------------
# Lecture du fichier d'entrée
# --------------------------------------------------------------------------------------
def read_parquet_input(con, path: str, col_label: str, col_city: str) -> tuple[list[str], list[str]]:
    """Lit un Parquet (s3:// ou local). Renvoie (libellés, communes), en texte, dans l'ordre du fichier."""
    columns = [d[0] for d in con.execute("SELECT * FROM read_parquet(?) LIMIT 0", [path]).description]
    for col in (col_label, col_city):
        if col not in columns:
            raise SystemExit(f"Colonne {col!r} introuvable dans {path} (colonnes : {columns})")
    rows = con.execute(
        f'SELECT CAST("{col_label}" AS VARCHAR), CAST("{col_city}" AS VARCHAR) '
        "FROM read_parquet(?, file_row_number = true) ORDER BY file_row_number",
        [path],
    ).fetchall()
    if not rows:
        raise SystemExit(f"Fichier vide : {path}")
    return [(label or "").strip() for label, _ in rows], [(city or "").strip() for _, city in rows]


def write_parquet_output(con, input_path: str, output: str, added_rows: list[dict]) -> None:
    """Écrit le Parquet de sortie : colonnes d'origine (avec leurs types) + colonnes ajoutées.

    Les colonnes ajoutées passent par un JSONL temporaire, joint au fichier d'entrée sur le
    numéro de ligne.
    """
    def typed(values: dict) -> dict:
        out = {k: (v if v != "" else None) for k, v in values.items()}
        for k in INT_COLUMNS:
            out[k] = int(out[k]) if out[k] is not None else None
        for k in FLOAT_COLUMNS:
            out[k] = float(out[k]) if out[k] is not None else None
        out["llm_websearch"] = {"true": True, "false": False}.get(out["llm_websearch"])
        return out

    columns = {c: "VARCHAR" for c in added_rows[0]}
    columns.update({c: "INTEGER" for c in INT_COLUMNS}, **{c: "DOUBLE" for c in FLOAT_COLUMNS}, llm_websearch="BOOLEAN")
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", encoding="utf-8", delete=False) as tmp:
        for i, values in enumerate(added_rows):
            tmp.write(json.dumps({"__row": i, **typed(values)}, ensure_ascii=False) + "\n")
    try:
        cols_sql = "{" + ", ".join(f"'{c}': '{t}'" for c, t in {"__row": "BIGINT", **columns}.items()) + "}"
        added = ", ".join(f"a.{c}" for c in columns)
        con.execute(f"""
            COPY (
                SELECT s.* EXCLUDE (file_row_number), {added}
                FROM read_parquet(?, file_row_number = true) s
                JOIN read_json(?, format = 'newline_delimited', columns = {cols_sql}) a
                  ON s.file_row_number = a.__row
                ORDER BY s.file_row_number
            ) TO '{output}' (FORMAT parquet)
        """, [input_path, tmp.name])
    finally:
        os.unlink(tmp.name)


# --------------------------------------------------------------------------------------
# Passe LLM
# --------------------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def duration(seconds: float) -> str:
    """Durée lisible : 42 s, 6 min, 2 h 10."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d}"


class Disjoncteur:
    """Arrête la passe LLM quand le fournisseur de recherche ne répond plus.

    Chaque résultat est noté dans le thread de son worker (noter), avant qu'il ne prenne le couple
    suivant : une fois le disjoncteur ouvert, aucun couple ne démarre plus (avec --workers 1, l'arrêt est
    exact ; sinon, les couples déjà en cours finissent). Règles :
      - couple abandonné (search_unavailable), même après une recherche réussie : compteur + 1 ;
        `seuil` couples d'affilée ouvrent le disjoncteur ;
      - erreur définitive (crédits, clé, autre 4xx, bogue) : ouverture immédiate ;
      - couple codé après une recherche réussie : compteur remis à 0 ;
      - couple sans recherche, ou en erreur du modèle : compteur inchangé.
    """

    def __init__(self, seuil: int):
        self.seuil = seuil
        self.ouvert = threading.Event()
        self.motif: str | None = None  # dernière erreur, à l'ouverture
        self.definitive = False
        self._suite = 0
        self._verrou = threading.Lock()

    def noter(self, result: dict) -> None:
        with self._verrou:
            panne = result.get("search_unavailable")
            if panne:
                self._suite += 1
                if not self.ouvert.is_set() and (panne == "definitive" or self._suite >= self.seuil):
                    self.definitive = panne == "definitive"
                    self.motif = (result.get("error") if self.definitive else
                                  f"{self._suite} couples abandonnés d'affilée ; dernière erreur : {result.get('error')}")
                    self.ouvert.set()
            elif not result.get("error") and any(not s.get("erreur") for s in result.get("searches") or []):
                self._suite = 0


def run_llm_pass(keys, run_cache: RunCache, nomenclature, provider, workers, websearch=True, exemples=None, force_search=True,
                 max_searches=MAX_SEARCHES, max_results=MAX_RESULTS, prompt: Prompt | None = None,
                 run_id: str | None = None) -> tuple[dict[tuple[str, str], dict], str | None, set[tuple[str, str]]]:
    """Classe les couples (libellé, commune) avec le LLM. Renvoie ({clé: résultat} (échecs inclus), arrêt,
    non lancés) : arrêt vaut None, ou le motif si la passe s'est arrêtée sur une panne de la recherche
    (Disjoncteur) ; non lancés = les couples que cet arrêt a empêchés de démarrer (sans résultat).

    Chaque succès est confié à run_cache (JSONL local, et checkpoint Parquet tous les 100).
    Affichage en direct : une ligne par résultat, et une ligne de suivi au moins toutes les
    HEARTBEAT secondes (avancement, appels en cours, estimation de la fin).
    """
    HEARTBEAT = 30
    results: dict[tuple[str, str], dict] = {}
    n_errors = n_abandons = 0
    t0 = last_log = time.monotonic()
    disjoncteur = Disjoncteur(ARRET_RECHERCHE)
    annonce = False
    sautes: set[tuple[str, str]] = set()  # couples non lancés : disjoncteur ouvert

    def tache(label: str, city: str) -> dict | None:
        """Un couple, dans un worker ; None (rien d'appelé) si le disjoncteur est ouvert."""
        if disjoncteur.ouvert.is_set():
            return None
        # nom relu à l'appel (classify_with_llm peut être remplacé, voir CLAUDE.md)
        result = classify_with_llm(label, city, nomenclature, provider, websearch=websearch, exemples=exemples,
                                   force_search=force_search, max_searches=max_searches, max_results=max_results,
                                   prompt=prompt, run_id=run_id)
        disjoncteur.noter(result)
        return result

    executor = ThreadPoolExecutor(max_workers=workers)
    futures = {executor.submit(tache, label, city): (label, city) for label, city in keys}
    pending = set(futures)
    try:
        while pending:
            finished, pending = wait(pending, timeout=HEARTBEAT, return_when=FIRST_COMPLETED)
            for future in finished:
                key = futures[future]
                result = future.result()  # classify_with_llm ne lève pas d'exception
                if result is None:  # pas lancé : passe arrêtée, la ligne reste en attente
                    sautes.add(key)
                    continue
                result["provider"] = provider if websearch else "none"
                results[key] = result
                if result["error"]:
                    n_errors += 1
                    n_abandons += bool(result.get("search_unavailable"))
                else:
                    run_cache.add(key, result)
                status = (f"{result['code']} ({result.get('confidence') or '?'})" if result["code"]
                          else f"ERREUR ({result['error']})")
                web = f"{len(result['searches'])} recherche(s)" if result["searches"] else "sans recherche"
                log(f"[LLM {len(results)}/{len(keys)}] {key[0]!r} ({key[1]!r}) -> {status} ; {web} ; {duration(result['duration_s'])}")
            if disjoncteur.ouvert.is_set() and not annonce:
                annonce = True
                log(f"\nRECHERCHE WEB INDISPONIBLE ({provider}) : {disjoncteur.motif}\n"
                    "  Passe LLM arrêtée : aucun nouveau couple ne démarre, ceux en cours finissent.")
            now = time.monotonic()
            if pending and now - last_log >= HEARTBEAT:
                elapsed = now - t0
                eta = f", fin estimée dans ~{duration(elapsed / len(results) * len(pending))}" if results else ""
                abandons = f" (dont {n_abandons} recherche web indisponible)" if n_abandons else ""
                log(f"  … {len(results)}/{len(keys)} terminés, {min(len(pending), workers)} en cours, "
                    f"{n_errors} erreur(s){abandons}, {duration(elapsed)} écoulées{eta}")
                last_log = now
    except KeyboardInterrupt:
        log("\nInterruption : les résultats déjà obtenus sont conservés (reprise possible).")
    finally:  # sur toute erreur, aucun appel encore en file ne part en arrière-plan
        arrete = disjoncteur.ouvert.is_set()  # avant vider() : un couple fini après une interruption ne compte pas
        executor.shutdown(wait=False, cancel_futures=True)
        tracage.vider()  # traces en attente envoyées à Langfuse
    abandons = f" (dont {n_abandons} recherche web indisponible)" if n_abandons else ""
    log(f"  passe LLM terminée : {len(results)} résultats, {n_errors} erreur(s){abandons}, "
        f"{duration(time.monotonic() - t0)}")
    if not arrete:
        return results, None, set()
    if disjoncteur.definitive:
        conseil = "erreur définitive : vérifier les crédits et la clé du fournisseur (SERPER_API_KEY pour Serper)"
    else:
        conseil = f"panne passagère{' ; état du service : ' + STATUTS[provider] if provider in STATUTS else ''}"
    log(f"  passe LLM arrêtée (recherche web indisponible, {conseil}) : "
        f"{len(sautes)} couple(s) non lancé(s), resté(s) en attente")
    return results, disjoncteur.motif, sautes


# --------------------------------------------------------------------------------------
# Construction des lignes de sortie
# --------------------------------------------------------------------------------------
def build_output_values(regex: dict, llm: dict | None, nomenclature: dict[str, str]) -> dict:
    """Valeurs des colonnes ajoutées pour une ligne."""
    values = dict.fromkeys(ADDED_COLUMNS, "")
    values["regex_status"] = regex["statut"]
    values["regex_rules"] = ",".join(regex["regles"])
    values["regex_tier"] = regex["tier"] or ""
    if regex["statut"] == "ambigu":
        values["regex_candidate_codes"] = ",".join(regex["codes_candidats"])

    if regex["statut"] == "code":  # code posé par la regex
        values["method"] = "regex"
        values["code"] = regex["code"]
        values["store_type"] = nomenclature.get(regex["code"], "")
        return values

    if llm is None:  # pas (encore) traité par le LLM
        values["method"] = "pending"
        return values

    values["llm_model"] = llm["model"]
    values["llm_search_provider"] = llm["provider"]
    values["llm_websearch"] = "true" if llm["searches"] else "false"
    values["llm_search_count"] = len(llm["searches"])
    values["llm_queries"] = " | ".join(s.get("requete", "") for s in llm["searches"])
    values["llm_justification"] = llm["justification"]
    values["llm_confidence"] = llm.get("confidence", "")  # absent des anciennes entrées du cache
    values["llm_tokens"] = llm["tokens"]
    for column, field in (("llm_calls", "calls"), ("llm_prompt_tokens", "prompt_tokens"),
                          ("llm_completion_tokens", "completion_tokens"), ("llm_duration_s", "duration_s"),
                          ("llm_inference_s", "inference_s"), ("llm_search_s", "search_s")):
        values[column] = llm.get(field)  # None (case vide) pour les entrées du cache plus anciennes que ces champs
    values["llm_prompt_version"] = llm.get("prompt_version")
    values["llm_trace_url"] = llm.get("trace_url")
    values["trace_json"] = json.dumps(llm["searches"], ensure_ascii=False)
    if llm["error"]:
        values["method"] = "error"
        values["error"] = llm["error"]
    else:
        values["method"] = "llm"
        values["code"] = llm["code"]
        values["store_type"] = nomenclature.get(llm["code"], "")
    return values


# --------------------------------------------------------------------------------------
# Consommation du run (metrics.json)
# --------------------------------------------------------------------------------------
def build_metrics(previous: dict | None, run_id: str, model: str, workers: int, started_at: str, ended_at: str,
                  wall_s: float, new_results: dict, all_results: dict, arret: str | None = None) -> dict:
    """Contenu de metrics.json : un dictionnaire plat.

    Les compteurs (temps réel, couples, appels, recherches, tokens) portent sur les appels de cette
    session (new_results, erreurs comprises), ajoutés à ceux des sessions précédentes (previous, None
    pour la 1re). Les statistiques par couple portent sur tous les couples codés par le LLM
    (all_results, cache compris) qui ont des mesures. `arret` : motif de l'arrêt de la passe sur une
    panne de la recherche (search_stops, last_search_stop), None sinon.
    """
    prev = previous or {}
    attempts = list(new_results.values())
    searches = [s for r in attempts for s in r["searches"]]

    def add(key: str, value):
        return (prev.get(key) or 0) + value

    def session_sum(field: str) -> int:
        return sum(r.get(field) or 0 for r in attempts)

    metrics = {
        "run_id": run_id, "model": model, "workers": workers,
        "sessions": add("sessions", 1),
        "started_at": prev.get("started_at") or started_at, "ended_at": ended_at,
        "llm_wall_s": round(add("llm_wall_s", wall_s), 1),
        "couples_called": add("couples_called", len(attempts)),
        "couples_error": add("couples_error", sum(1 for r in attempts if r["error"])),
        "couples_search_unavailable": add("couples_search_unavailable", sum(1 for r in attempts if r.get("search_unavailable"))),
        "search_stops": add("search_stops", 1 if arret else 0),
        "last_search_stop": f"{ended_at} {arret}" if arret else prev.get("last_search_stop"),
        "model_calls": add("model_calls", session_sum("calls")),
        "searches": add("searches", len(searches)),
        "search_credits": add("search_credits", sum(s.get("credits") or 0 for s in searches)),
        "prompt_tokens": add("prompt_tokens", session_sum("prompt_tokens")),
        "completion_tokens": add("completion_tokens", session_sum("completion_tokens")),
        "total_tokens": add("total_tokens", session_sum("tokens")),
    }
    metrics["couples_per_min"] = round(60 * metrics["couples_called"] / metrics["llm_wall_s"], 1) if metrics["llm_wall_s"] else 0.0

    measured = [r for r in all_results.values() if not r["error"] and r.get("duration_s") is not None]
    durations = sorted(r["duration_s"] for r in measured)

    def mean(field: str) -> float:
        return round(sum(r.get(field) or 0 for r in measured) / len(measured), 2) if measured else 0.0

    n = len(durations)
    metrics.update({
        "couples_measured": n,
        "duration_mean_s": mean("duration_s"),
        "duration_median_s": round((durations[(n - 1) // 2] + durations[n // 2]) / 2, 2) if n else 0.0,
        "duration_p90_s": durations[max(0, -(-9 * n // 10) - 1)] if n else 0.0,  # rang ceil(0,9 n)
        "inference_mean_s": mean("inference_s"),
        "search_mean_s": mean("search_s"),
        "tokens_mean": round(sum(r.get("tokens") or 0 for r in measured) / n) if n else 0,
    })
    return metrics


def write_summary(folder: str, values: dict) -> None:
    """Un fichier texte par valeur : le format des paramètres de sortie d'une étape Argo."""
    Path(folder).mkdir(parents=True, exist_ok=True)
    for name, value in values.items():
        (Path(folder) / name).write_text(str(value), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Code les enseignes d'un fichier Parquet : regex d'abord, LLM + recherche web ensuite.")
    ap.add_argument("input", nargs="?", help="fichier Parquet, s3:// ou local : libellé de l'enseigne et commune (absent avec --resume)")
    ap.add_argument("--resume", metavar="RUN_ID", help="reprend un run interrompu : entrée et options sont relues dans son run.json")
    ap.add_argument("--runs-dir", default=f"{S3_DIR}/runs", help="dossier des runs, s3:// ou local (défaut : runs/ du S3)")
    # Options du run (défaut None ici pour repérer celles données à tort avec --resume ; vraies valeurs : RUN_OPTIONS)
    ap.add_argument("--col-label", help="colonne du libellé (défaut MAG_DEP)")
    ap.add_argument("--col-city", help="colonne de la commune (défaut COM_DEP)")
    ap.add_argument("--nomenclature", help="nomenclature, s3:// ou locale (défaut : nmcl_magasins_exemples.csv du S3, avec exemples annotés)")
    ap.add_argument("--tiers", nargs="+", choices=["A", "B"], help="tiers de règles regex utilisés (défaut : A B)")
    ap.add_argument("--search-provider", choices=list(PROVIDERS), help="fournisseur de recherche web (défaut : SEARCH_PROVIDER du .env, sinon searxng)")
    ap.add_argument("--force-search", action=argparse.BooleanOptionalAction,
                    help="impose au moins une recherche web par libellé envoyé au LLM (défaut) ; "
                         "--no-force-search laisse le modèle décider s'il cherche")
    ap.add_argument("--no-websearch", action="store_true", default=None, help="le modèle répond sans l'outil de recherche web (aucun appel SearXNG/Serper)")
    ap.add_argument("--max-searches", type=positive_int, metavar="N",
                    help=f"nombre maximal de recherches web par enseigne (défaut {MAX_SEARCHES})")
    ap.add_argument("--max-results", type=positive_int, metavar="N",
                    help=f"nombre maximal de résultats que le modèle peut demander pour une recherche (défaut {MAX_RESULTS})")
    ap.add_argument("--cache", nargs="+", metavar="RUN_OU_FICHIER",
                    help="sorties de runs précédents : identifiants de run (cherchés dans --runs-dir) ou fichiers "
                         "…_coded.parquet, s3:// ou locaux, jokers permis (entre guillemets) : "
                         "un couple (libellé, commune) qu'elles ont déjà codé reprend leur prédiction la plus récente, "
                         "sans regex ni LLM (défaut : pas de cache)")
    ap.add_argument("--cache-methods", nargs="+", choices=["regex", "llm"],
                    help="méthodes des lignes reprises du cache (défaut : llm ; regex llm pour tout reprendre)")
    ap.add_argument("--cache-websearch", action="store_true", default=None,
                    help="ne reprend du cache que les réponses du LLM qui ont fait au moins une recherche web")
    ap.add_argument("--prompt-source", choices=SOURCES,
                    help="langfuse (défaut) : prompt versionné dans Langfuse ; fichier : copie locale llm/prompts/classification.txt")
    ap.add_argument("--prompt-label", metavar="ETIQUETTE", help=f"étiquette de la version Langfuse du prompt (défaut {ETIQUETTE})")
    ap.add_argument("--prompt-version", type=positive_int, metavar="N", help="numéro de version Langfuse du prompt (prend le pas sur --prompt-label)")
    # Options d'exécution (permises aussi avec --resume)
    ap.add_argument("--no-llm", action="store_true", help="regex seulement : les lignes non codées restent en 'pending'")
    ap.add_argument("--dry-run", action="store_true", help="affiche les comptes et le nombre d'appels LLM prévus, sans rien appeler ni écrire")
    ap.add_argument("--limit", type=int, help="nombre maximal d'appels LLM (couples libellé/commune distincts) ; le reste reste en 'pending'")
    ap.add_argument("--workers", type=int, default=4, help="appels LLM en parallèle (défaut 4)")
    ap.add_argument("--summary-dir", metavar="DOSSIER",
                    help="écrit dans ce dossier local, une fois la sortie écrite, un fichier par valeur : run_id, n_cache et n_regex "
                         "(lignes), n_llm (couples encore à classer par le LLM) ; pour enchaîner des étapes (Argo)")
    ap.add_argument("--fail-if-incomplete", action="store_true",
                    help=f"code retour {EXIT_INCOMPLETE} s'il reste des lignes en attente ou en erreur (0 par défaut)")
    args = ap.parse_args()

    # 0. Run : nouveau, ou reprise d'un run existant
    if (args.input is None) == (args.resume is None):
        ap.error("donner soit un fichier d'entrée, soit --resume <identifiant du run>")
    if args.resume:
        given = [o for o in RUN_OPTIONS if getattr(args, o) is not None]
        if given:
            ap.error("avec --resume, les options du run sont relues dans son run.json : retirer "
                     + ", ".join("--" + o.replace("_", "-") for o in given))
        run_id = args.resume.strip().strip("/")
    else:
        if not args.input.endswith(".parquet"):
            raise SystemExit(f"L'entrée doit être un fichier Parquet (.parquet) : {args.input}")
        run_id = new_run_id()
    run_dir = f"{args.runs_dir.rstrip('/')}/{run_id}"
    local_cache = DATA_DIR / "cache" / f"{run_id}.jsonl"
    resume_cmd = f"uv run run.py --resume {run_id}" + (f" --runs-dir {args.runs_dir}" if args.runs_dir != ap.get_default("runs_dir") else "")

    # Identifiants S3 seulement si l'on lit ou écrit sur le S3 (un essai local reste hors ligne).
    con = connect() if (is_s3(run_dir) and (args.resume or not args.dry_run) or is_s3(args.input or "")
                        or output_cache.needs_s3(args.cache or [], args.runs_dir)) else duckdb.connect()
    if args.resume:
        info = read_run_info(con, run_dir)
        if info["complete"]:
            log(f"Le run {run_id} est déjà terminé : sortie dans {run_dir}/.")
            if has_cache(con, run_dir, local_cache) and not args.dry_run and delete_cache(con, run_dir, run_id, local_cache):
                log("  cache supprimé (il restait d'une suppression interrompue)")
            return 0
        params = {k: info[k] for k in ("input", "col_label", "col_city", "nomenclature", "tiers", "search_provider", "force_search", "websearch")}
        # options absentes des run.json antérieurs
        params.update({o: info.get(o) or RUN_OPTIONS[o] for o in ("max_searches", "max_results")})
        # options du cache : idem ; liste de fichiers figée à la création du run
        params.update(cache=info.get("cache") or None, cache_methods=info.get("cache_methods") or RUN_OPTIONS["cache_methods"],
                      cache_websearch=bool(info.get("cache_websearch")))
        if (is_s3(params["input"]) or any(is_s3(p) for p in params["cache"] or [])) and not is_s3(run_dir):
            con = connect()
        log(f"Reprise du run {run_id} ({run_dir}/)")
    else:
        opts = {o: d if getattr(args, o) is None else getattr(args, o) for o, d in RUN_OPTIONS.items()}
        params = {"input": args.input, "col_label": opts["col_label"], "col_city": opts["col_city"],
                  "nomenclature": opts["nomenclature"], "tiers": list(opts["tiers"]),
                  "search_provider": resolve_provider(opts["search_provider"]),
                  "force_search": opts["force_search"], "websearch": not opts["no_websearch"],
                  "max_searches": opts["max_searches"], "max_results": opts["max_results"],
                  # jokers développés ici : une reprise relit exactement les mêmes fichiers
                  "cache": output_cache.resolve_files(con, opts["cache"], args.runs_dir) if opts["cache"] else None,
                  "cache_methods": list(opts["cache_methods"]), "cache_websearch": bool(opts["cache_websearch"])}
        if opts["prompt_source"] == "fichier" and (args.prompt_label or args.prompt_version):
            ap.error("--prompt-label et --prompt-version désignent une version Langfuse : sans objet avec --prompt-source fichier")

    # Prompt : chargé une fois, avant tout appel (même en --dry-run ou --no-llm : la version est fixée à la création du run)
    if args.resume:
        prompt = prompt_du_run(info.get("prompt"))
        params["prompt"] = info.get("prompt")
    else:
        prompt = charger(opts["prompt_source"], opts["prompt_label"], opts["prompt_version"])
        params["prompt"] = prompt.info()
    log(f"  {prompt.decrire()}")

    nomenclature = load_nomenclature(params["nomenclature"])  # chargée une fois, injectée dans chaque prompt
    exemples = load_examples(params["nomenclature"])  # {} si la nomenclature n'a pas de colonne exemples
    labels, cities = read_parquet_input(con, params["input"], params["col_label"], params["col_city"])

    print(f"{len(labels)} lignes lues dans {params['input']}", file=sys.stderr)

    # 0 bis. Cache : prédictions de sorties de runs précédents (--cache) ; ces lignes sautent la regex et le LLM
    from_cache: dict[tuple[str, str], dict] = {}
    if params["cache"]:
        from_cache = output_cache.load(con, params["cache"], list(dict.fromkeys(zip(labels, cities))),
                                       params["col_label"], params["col_city"], nomenclature, ADDED_COLUMNS,
                                       methods=params["cache_methods"], websearch_only=params["cache_websearch"])
        n_rows = sum(1 for k in zip(labels, cities) if k in from_cache)
        kept = "lignes " + " et ".join(params["cache_methods"]) + (", LLM avec recherche web" if params["cache_websearch"] else "")
        print(f"  cache      {n_rows:6d}  ({100 * n_rows / len(labels):.1f} %) : {len(from_cache)} couple(s) repris de "
              f"{len(params['cache'])} fichier(s) ({kept})", file=sys.stderr)

    # 1. Passe regex (lignes hors cache ; None pour les lignes reprises du cache)
    tiers = tuple(params["tiers"])
    regex_cache: dict[str, dict] = {}
    regex_results = []
    for label, city in zip(labels, cities):
        if (label, city) in from_cache:
            regex_results.append(None)
            continue
        if label not in regex_cache:
            regex_cache[label] = rules.coder(label, tiers)
        regex_results.append(regex_cache[label])
    status_counts = collections.Counter(r["statut"] for r in regex_results if r is not None)
    for status in ("code", "ambigu", "aucune"):
        print(f"  regex {status:10s} {status_counts[status]:6d}  ({100 * status_counts[status] / len(labels):.1f} %)", file=sys.stderr)

    # 2. Couples (libellé, commune) à envoyer au LLM, dans l'ordre du fichier ; cache du run si reprise
    keys = list(dict.fromkeys(
        (lab, cit) for lab, cit, r in zip(labels, cities, regex_results) if r is not None and r["statut"] in ("ambigu", "aucune")
    ))
    cache, not_exported = load_cache(con, run_dir, local_cache) if args.resume else ({}, [])
    to_call = [k for k in keys if k not in cache]
    if args.limit is not None:
        to_call = to_call[: args.limit]
    n_cached = sum(1 for k in keys if k in cache)
    print(f"  à classer par le LLM : {len(keys)} couples (libellé, commune) distincts, dont {n_cached} déjà dans le cache du run", file=sys.stderr)

    if args.dry_run:
        n_calls = 0 if args.no_llm else len(to_call)
        print(f"  [dry-run] appels LLM qui seraient faits : {n_calls}", file=sys.stderr)
        return 0

    # 3. Vérifications avant tout appel, puis run.json (un run qui échoue ici ne laisse pas de dossier)
    provider, websearch, force_search = params["search_provider"], params["websearch"], params["force_search"]
    will_call = bool(to_call) and not args.no_llm
    if will_call:
        try:
            if websearch:
                check_provider(provider)
            from llm.client import get_client
            get_client()  # vérifie LLM_LAB_API_KEY
            model = os.getenv("LLM_LAB_MODEL")
            if not model:
                raise ValueError("LLM_LAB_MODEL est absent du fichier .env")
            cached_models = {r["model"] for r in cache.values()} - {""}
            if cached_models - {model}:
                raise ValueError(f"le run a été commencé avec {', '.join(sorted(cached_models))}, et le .env indique "
                                 f"{model} : un même run ne doit pas mélanger deux modèles")
        except (ValueError, RuntimeError) as e:
            print(f"Erreur : {e}.", file=sys.stderr)
            return 1
    if not args.resume or will_call:  # reprise : réécrit à l'identique, pour échouer avant tout appel si l'écriture est refusée
        write_run_info(con, run_dir, {"run_id": run_id, **params, "complete": False})
    if not args.resume:
        log(f"Run {run_id} : {run_dir}/")

    # 4. Passe LLM ; les lignes du cache local pas encore exportées partent au prochain checkpoint
    llm_results = dict(cache)
    new_results: dict = {}
    arret = None  # motif, si la passe LLM s'arrête sur une panne de la recherche
    non_lances: set = set()  # couples que cet arrêt a empêchés de démarrer
    run_cache = RunCache(con, run_dir, local_cache, buffer=not_exported)
    try:
        if will_call:
            if not websearch:
                search = "sans recherche web" + (" (--force-search ignoré)" if force_search else "")
            else:
                mode = "recherche obligatoire" if force_search else "recherche au choix du modèle"
                search = f"{mode}, fournisseur : {provider}, {params['max_searches']} recherche(s) au plus par enseigne"
            log(f"  appels LLM : {len(to_call)} ({search}, {args.workers} en parallèle) ; "
                f"un suivi s'affiche au moins toutes les 30 s")
            log(f"  {tracage.demarrer()}")
            started_at, t_pass = datetime.now(timezone.utc).isoformat(timespec="seconds"), time.monotonic()
            new_results, arret, non_lances = run_llm_pass(to_call, run_cache, nomenclature, provider, max(args.workers, 1),
                                              websearch=websearch, exemples=exemples, force_search=force_search,
                                              max_searches=params["max_searches"], max_results=params["max_results"],
                                              prompt=prompt, run_id=run_id)
            wall_s = time.monotonic() - t_pass
            llm_results.update(new_results)
    finally:
        run_cache.flush()
        run_cache.close()

    # 5. Écriture du fichier de sortie
    added_rows = []
    for label, city, regex in zip(labels, cities, regex_results):
        if regex is None:  # reprise du cache, colonnes telles quelles (cache_source = fichier d'origine)
            added_rows.append(dict(from_cache[(label, city)]))
            continue
        llm = None if regex["statut"] == "code" else llm_results.get((label, city))
        values = build_output_values(regex, llm, nomenclature)
        if values["method"] == "pending" and (label, city) in non_lances:
            values["error"] = NON_TRAITE
        added_rows.append({c: "" if values[c] is None else str(values[c]) for c in ADDED_COLUMNS})
    # Cohérence : libellés équivalents (SAS, pluriel, article…) mais codes différents
    codes = [v["code"] for v in added_rows]
    for values, flag in zip(added_rows, colonne_coherence(labels, codes)):
        values["coherence_codes"] = flag
    divergents = groupes_divergents(labels, codes)
    method_counts = collections.Counter(v["method"] for v in added_rows)
    output = f"{run_dir}/{Path(params['input']).name.removesuffix('.parquet')}_coded.parquet"
    if not is_s3(output):
        Path(output).parent.mkdir(parents=True, exist_ok=True)
    write_parquet_output(con, params["input"], output, added_rows)
    print(f"\nFichier écrit : {output}", file=sys.stderr)
    print("  méthode : " + ", ".join(f"{m} {n}" for m, n in sorted(method_counts.items()))
          + (f" (dont {sum(1 for r in regex_results if r is None)} reprises du cache, colonne cache_source)" if from_cache else ""),
          file=sys.stderr)
    if divergents:
        print(f"  cohérence : {len(divergents)} groupe(s) de libellés équivalents aux codes différents "
              f"(colonne coherence_codes) :", file=sys.stderr)
        print("\n".join(resume(divergents, 10)), file=sys.stderr)

    if args.summary_dir:
        write_summary(args.summary_dir, {
            "run_id": run_id, "n_cache": sum(1 for r in regex_results if r is None), "n_regex": status_counts["code"],
            "n_llm": sum(1 for k in keys if k not in llm_results or llm_results[k]["error"]),
        })

    # 5 bis. Consommation (temps, tokens), cumulée sur les sessions du run, dans metrics.json
    if will_call:
        ended_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        session = build_metrics(None, run_id, model, args.workers, started_at, ended_at, wall_s, new_results, new_results,
                                arret)
        print(f"  consommation de la session : {session['couples_called']} couple(s), {session['model_calls']} appel(s) "
              f"au modèle, {session['total_tokens']} tokens (prompt {session['prompt_tokens']}, réponse "
              f"{session['completion_tokens']}), durée médiane {session['duration_median_s']} s par couple, "
              f"{session['couples_per_min']} couples/min", file=sys.stderr)
        try:
            path = write_metrics(con, run_dir, build_metrics(read_metrics(con, run_dir), run_id, model, args.workers,
                                                             started_at, ended_at, wall_s, new_results, llm_results, arret))
            print(f"  consommation du run (toutes sessions) : {path}", file=sys.stderr)
        except Exception as e:  # S3 injoignable… : la consommation par couple reste dans la sortie
            log(f"  ATTENTION : metrics.json non écrit ({type(e).__name__}: {e})")

    # 6. Fin du run : complet -> le cache fait doublon avec la sortie et est supprimé ; sinon il est gardé
    n_pending, n_error = method_counts["pending"], method_counts["error"]
    if n_pending or n_error:
        cause = (f"\n  Passe LLM arrêtée : recherche web indisponible ({arret}). Les lignes en erreur « Recherche web "
                 f"indisponible » et celles en attente « Non traité » seront faites à la reprise." if arret else "")
        log(f"\nRun incomplet ({n_pending} ligne(s) en attente, {n_error} en erreur) : cache gardé.{cause}\n"
            f"  Pour reprendre : {resume_cmd}")
        return EXIT_INCOMPLETE if args.fail_if_incomplete else 0
    n_written = con.execute("SELECT count(*) FROM read_parquet(?)", [output]).fetchone()[0]
    if n_written != len(labels):
        log(f"\nATTENTION : la sortie a {n_written} lignes au lieu de {len(labels)} : cache gardé.\n"
            f"  Pour reprendre : {resume_cmd}")
        return 1
    write_run_info(con, run_dir, {"run_id": run_id, **params, "complete": True})
    if has_cache(con, run_dir, local_cache) and delete_cache(con, run_dir, run_id, local_cache):
        log("\nRun complet : cache supprimé (la sortie contient tous les résultats).")
    else:
        log("\nRun complet.")
    return 0


def prompt_du_run(stored: dict | None) -> Prompt:
    """Reprise : le prompt noté dans run.json à la création du run. Langfuse : la même version ; copie
    locale : elle ne doit pas avoir changé. Un run créé avant le versionnage reprend la copie locale."""
    if not stored:
        log("  run créé avant le versionnage du prompt : copie locale utilisée")
        return charger("fichier")
    if stored["source"] == "langfuse":
        prompt = charger("langfuse", stored.get("etiquette"), stored["version"])
    else:
        prompt = charger("fichier")
    if stored.get("sha256") and prompt.empreinte != stored["sha256"]:
        raise SystemExit(f"Le prompt a changé depuis la création du run ({prompt.decrire()}) : une reprise doit utiliser "
                         "le même. Remettre la copie locale (git) ou lancer un nouveau run.")
    return prompt


def stop_like_ctrl_c(signum, frame) -> None:
    """SIGTERM (arrêt d'un pod Argo) : comme Ctrl+C, les réponses déjà obtenues sont écrites dans le dossier du run."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # uv transmet le signal une seconde fois
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_like_ctrl_c)
    sys.exit(main())
