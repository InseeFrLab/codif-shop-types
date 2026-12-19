"""
classification.py : classification d'une enseigne par le LLM (avec recherche web).

Brique réutilisable par run.py (traitement d'un fichier) et classify.py (une enseigne) :
    - load_nomenclature : lit la nomenclature (sur le S3 par défaut) -> {code: libellé} ;
                          chargée une fois par run, puis injectée dans chaque prompt
    - load_examples     : lit les exemples annotés de la nomenclature enrichie -> {code: [exemples]}
                          (fichier construit par llm/nomenclature_exemples.py)
    - build_prompt      : remplit le prompt (llm/prompt.py : version Langfuse, ou copie locale
                          llm/prompts/classification.txt)
    - parse_answer      : extrait et valide le JSON renvoyé par le modèle
    - classify_with_llm : enchaîne les trois et renvoie un résultat structuré,
                          sans jamais lever d'exception (les erreurs sont dans le résultat) ;
                          chaque couple est une trace Langfuse (llm/tracage.py), si Langfuse est configuré
"""

import csv
import io
import json
import os
import re
import time
import unicodedata
from pathlib import Path

from common.s3 import S3_DIR, read_bytes
from common.search_providers import RechercheIndisponible, resolve_provider
from llm import tracage
from llm.prompt import Prompt, lire_fichier, remplir
from llm.websearch import DEFAULT_RESULTS, MAX_RESULTS, MAX_SEARCHES, run_agent

# Nomenclature enrichie : code;libellé;exemples (voir llm/nomenclature_exemples.py).
DEFAULT_NOMENCLATURE = f"{S3_DIR}/nmcl_magasins_exemples.csv"
SEPARATEUR_EXEMPLES = " | "
CONFIANCES = ("haute", "moyenne", "basse")

def _read_rows(path: str | Path) -> list[dict]:
    """Lignes d'un CSV séparé par des ";" (S3 ou local), en UTF-8 ou, à défaut, en cp1252."""
    raw = read_bytes(str(path))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    return list(csv.DictReader(io.StringIO(text, newline=""), delimiter=";"))


def load_nomenclature(path: str | Path = DEFAULT_NOMENCLATURE) -> dict[str, str]:
    """Lit la nomenclature (brute ou enrichie) -> {code: libellé}. La colonne exemples est ignorée."""
    # strip() : certains libellés ont un espace parasite en tête (ex. code 421).
    return {row["code"].strip(): row["libellé"].strip() for row in _read_rows(path)}


def load_examples(path: str | Path = DEFAULT_NOMENCLATURE) -> dict[str, list[str]]:
    """Exemples annotés par code -> {code: [exemples]} ; {} si le fichier n'a pas de colonne exemples."""
    return {
        row["code"].strip(): row["exemples"].split(SEPARATEUR_EXEMPLES)
        for row in _read_rows(path)
        if (row.get("exemples") or "").strip()
    }


def build_prompt(
    libelle: str, ville: str, nomenclature: dict[str, str], exemples: dict[str, list[str]] | None = None,
    force_search: bool = False, max_searches: int = MAX_SEARCHES, max_results: int = MAX_RESULTS,
    prompt: Prompt | None = None,
) -> str:
    """Remplit le prompt avec la nomenclature (et ses exemples annotés) et l'enseigne à classer.

    `prompt` : celui du run (llm/prompt.py, chargé une fois) ; par défaut, la copie locale. Ses variables
    s'écrivent {{nom}}, comme dans Langfuse ; les consignes de recherche viennent de sa config, selon le mode.
    """
    prompt = prompt or lire_fichier()
    exemples = exemples or {}
    lignes = []
    for code, lib in nomenclature.items():
        ligne = f"{code};{lib}"
        if exemples.get(code):
            ligne += f" (exemples annotés : {', '.join(exemples[code])})"
        lignes.append(ligne)
    consignes = prompt.consignes["obligatoire" if force_search else "libre"]
    return remplir(
        prompt.texte,
        nomenclature="\n".join(lignes),
        libelle=libelle,
        consignes_recherche=remplir(consignes, max_recherches=max_searches),
        resultats_defaut=min(DEFAULT_RESULTS, max_results),
        max_resultats=max_results,
        ville=ville or "(non renseignée)",
    )


def parse_answer(text: str, nomenclature: dict[str, str]) -> dict:
    """Extrait le JSON de la réponse du modèle et vérifie que le code existe.

    Lève ValueError (avec un message clair) si la réponse est inexploitable.
    """
    # Le modèle peut entourer le JSON de texte ou d'un bloc ```json : on prend
    # simplement ce qui se trouve entre la première "{" et la dernière "}".
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError("aucun objet JSON dans la réponse du modèle")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON invalide dans la réponse du modèle ({e})") from e

    code = str(data.get("code", "")).strip()
    if code not in nomenclature:
        raise ValueError(f"le code {code!r} n'existe pas dans la nomenclature")

    return {
        "code": code,
        "libelle": nomenclature[code],  # recopié depuis la nomenclature, pas du modèle
        "confiance": normalize_confidence(data.get("confiance")),
        "justification": data.get("justification", ""),
    }


def normalize_confidence(value) -> str:
    """'Haute', ' MOYENNE ', 'basse' -> haute/moyenne/basse ; toute autre valeur -> "".

    Une confiance absente ou invalide ne fait pas échouer la ligne : le code reste exploitable.
    """
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().strip().lower()
    return text if text in CONFIANCES else ""


def copy_stats(result: dict, stats: dict, start: float) -> None:
    """Recopie dans `result` la consommation cumulée par run_agent (appels, tokens, temps)
    et la durée totale depuis `start` (time.monotonic()). Durées arrondies à 0,01 s."""
    for key in ("calls", "tokens", "prompt_tokens", "completion_tokens"):
        result[key] = stats.get(key, 0)
    for key in ("inference_s", "search_s"):
        result[key] = round(stats.get(key, 0.0), 2)
    result["duration_s"] = round(time.monotonic() - start, 2)


def classify_with_llm(
    label: str, city: str, nomenclature: dict[str, str], provider: str | None = None,
    websearch: bool = True, exemples: dict[str, list[str]] | None = None, force_search: bool = False,
    max_searches: int = MAX_SEARCHES, max_results: int = MAX_RESULTS,
    prompt: Prompt | None = None, run_id: str | None = None,
) -> dict:
    """Classe une enseigne avec le LLM (et la recherche web si le modèle la juge utile).

    `prompt` : le prompt du run (llm/prompt.py ; par défaut, la copie locale). `run_id` : session
    Langfuse de la trace (aucune hors d'un run).

    Renvoie un dictionnaire sérialisable en JSON :
      - code, confidence, justification : le résultat (code None en cas d'échec ; confidence =
                              haute/moyenne/basse, "" si le modèle ne l'a pas donnée) ;
      - searches            : détail des recherches web lancées (liste vide si aucune) ;
      - calls, tokens       : nombre d'appels au modèle et tokens consommés (total), dont
                              prompt_tokens (prompt) et completion_tokens (réponse) ;
      - duration_s          : durée totale du classement, en secondes, dont inference_s (attente
                              du modèle) et search_s (attente des recherches web) ;
      - model, provider     : modèle LLM et fournisseur de recherche utilisés ;
      - prompt_version      : version Langfuse du prompt (None pour la copie locale) ;
      - trace_url           : lien vers la trace Langfuse du couple (None sans Langfuse) ;
      - error, raw_answer   : message d'erreur et réponse brute du modèle en cas d'échec ;
      - search_unavailable  : "temporaire" ou "definitive" si le couple a été abandonné parce que le
                              fournisseur de recherche n'a pas pu répondre (error commence alors par
                              « Recherche web indisponible ») ; None sinon. Lu par le disjoncteur de run.py.
    """
    prompt = prompt or lire_fichier()
    result = {
        "code": None,
        "confidence": "",
        "justification": "",
        "searches": [],
        "calls": 0,
        "tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "duration_s": 0.0,
        "inference_s": 0.0,
        "search_s": 0.0,
        "model": os.getenv("LLM_LAB_MODEL", ""),
        "provider": provider or "",
        "prompt_version": prompt.version,
        "trace_url": None,
        "error": None,
        "raw_answer": None,
        "search_unavailable": None,
    }
    force_search = force_search and websearch  # sans outil, pas de recherche à imposer
    reglages = {"recherche_obligatoire": force_search, "recherche_web": websearch, "max_recherches": max_searches,
                "max_resultats": max_results, "prompt": prompt.decrire()}
    with tracage.couple(label, city, run_id, prompt, tags=[result["model"], provider if websearch else "sans recherche"],
                        metadata=reglages) as trace:
        result["trace_url"] = trace.trace_url
        _classify(result, label, city, nomenclature, provider, websearch, exemples, force_search,
                  max_searches, max_results, prompt)
        if result["error"]:
            trace.update(output={"erreur": result["error"], "reponse_brute": result["raw_answer"]},
                         level="ERROR", status_message=result["error"])
        else:
            trace.update(output={"code": result["code"], "libelle": nomenclature[result["code"]],
                                 "confiance": result["confidence"], "justification": result["justification"]})
    return result


def _classify(result: dict, label, city, nomenclature, provider, websearch, exemples, force_search,
              max_searches, max_results, prompt) -> None:
    """Le classement lui-même : remplit `result` (voir classify_with_llm), sans lever d'exception."""
    stats: dict = {}
    start = time.monotonic()
    try:
        text = build_prompt(label, city, nomenclature, exemples, force_search, max_searches, max_results, prompt)
        answer, searches = run_agent(
            [{"role": "user", "content": text}], provider, stats=stats, verbose=False,
            websearch=websearch, force_search=force_search, max_searches=max_searches, max_results=max_results,
        )
    except RechercheIndisponible as e:  # fournisseur en panne : couple abandonné, pas de réponse sans recherche
        details = e.details or {}
        tentatives = details.get("tentatives", 1)
        result["error"] = (f"Recherche web indisponible ({resolve_provider(provider)}) : {e.raison} "
                           f"({tentatives} tentative{'s' if tentatives > 1 else ''})")
        result["search_unavailable"] = "temporaire" if e.reessayer else "definitive"
        result["searches"] = e.recherches
        copy_stats(result, stats, start)
        return
    except Exception as e:  # réseau, clé invalide, réponse du modèle illisible, etc.
        result["error"] = f"{type(e).__name__}: {e}"
        copy_stats(result, stats, start)
        return

    copy_stats(result, stats, start)
    result["searches"] = searches
    result["raw_answer"] = answer
    try:
        parsed = parse_answer(answer, nomenclature)
    except ValueError as e:
        result["error"] = str(e)
        return
    result["code"] = parsed["code"]
    result["confidence"] = parsed["confiance"]
    result["justification"] = parsed["justification"]
