"""
classify.py : classe une enseigne de magasin dans la nomenclature de magasins.

PRINCIPE
    On construit un prompt (version Langfuse étiquetée production, ou copie locale
    llm/prompts/classification.txt : voir prompt.py) contenant la
    nomenclature (nmcl_magasins.csv) et l'enseigne à classer. Le modèle llm.lab
    peut chercher sur le web (outil web_search, voir websearch.py) puis répond
    par un objet JSON {"code": ..., "justification": ...}. On vérifie que le
    code existe dans la nomenclature, on ajoute au résultat si une recherche web
    a été lancée (champ "recherche_web") et ce que l'appel a consommé (champ
    "consommation" : appels au modèle, tokens, durées), et on l'affiche. Si Langfuse
    est configuré, l'appel est une trace (champ "trace_langfuse" : son lien).

STRUCTURE DU FICHIER
    - load_nomenclature, classify_with_llm : voir classification.py
    - main : lecture des arguments, appel du modèle, affichage

    Pour coder tout un fichier (règles regex d'abord, LLM pour le reste), utiliser run.py.

PRÉREQUIS
    - Le .env doit être rempli, et le fournisseur de recherche choisi doit être
      disponible : SearXNG lancé (./common/setup_searxng.sh) ou SERPER_API_KEY renseignée.

UTILISATION
    uv run -m llm.classify "ELECTRO DEPOT" --city 57
    uv run -m llm.classify "AIR BNB"
    uv run -m llm.classify "MK2" --city PARIS --search-provider serper
    uv run -m llm.classify "MK2" --city PARIS --prompt-source fichier   # copie locale du prompt
    Un seul appel à la fois : un nom d'enseigne par exécution.
    Le fournisseur de recherche (searxng ou serper) se choisit avec l'option
    --search-provider ou la variable SEARCH_PROVIDER du .env.
"""

import argparse
import json
import sys

from common.search_providers import PROVIDERS, check_provider, resolve_provider
from llm import tracage
from llm.classification import DEFAULT_NOMENCLATURE, classify_with_llm, load_examples, load_nomenclature
from llm.prompt import ETIQUETTE, SOURCES, charger
from llm.websearch import MAX_RESULTS, MAX_SEARCHES, positive_int


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Classe une enseigne de magasin dans la nomenclature."
    )
    parser.add_argument("libelle", help="nom de l'enseigne, ex. \"ELECTRO DEPOT\"")
    parser.add_argument("--city", default="", help="ville (optionnel)")
    parser.add_argument(
        "--nomenclature",
        default=DEFAULT_NOMENCLATURE,
        help="fichier CSV de la nomenclature, s3:// ou local (défaut : nmcl_magasins_exemples.csv du S3)",
    )
    parser.add_argument(
        "--search-provider",
        choices=list(PROVIDERS),
        help="fournisseur de recherche web (défaut : variable SEARCH_PROVIDER du "
        ".env, sinon searxng)",
    )
    parser.add_argument(
        "--force-search",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="impose au moins une recherche web (défaut) ; --no-force-search laisse le modèle décider",
    )
    parser.add_argument("--max-searches", type=positive_int, default=MAX_SEARCHES, metavar="N",
                        help="nombre maximal de recherches web (défaut : %(default)s)")
    parser.add_argument("--max-results", type=positive_int, default=MAX_RESULTS, metavar="N",
                        help="nombre maximal de résultats que le modèle peut demander par recherche (défaut : %(default)s)")
    parser.add_argument("--prompt-source", choices=SOURCES, default="langfuse",
                        help="langfuse (défaut) : prompt versionné dans Langfuse ; fichier : copie locale")
    parser.add_argument("--prompt-label", default=ETIQUETTE, metavar="ETIQUETTE",
                        help="étiquette de la version Langfuse du prompt (défaut : %(default)s)")
    parser.add_argument("--prompt-version", type=positive_int, metavar="N",
                        help="numéro de version Langfuse du prompt (prend le pas sur --prompt-label)")
    args = parser.parse_args()

    # On vérifie le fournisseur (nom, clé API) avant d'appeler le modèle, pour
    # échouer tout de suite avec un message clair.
    provider = resolve_provider(args.search_provider)
    try:
        check_provider(provider)
    except ValueError as e:
        print(f"Erreur : {e}.", file=sys.stderr)
        return 1

    prompt = charger(args.prompt_source, args.prompt_label, args.prompt_version)
    print(f"{prompt.decrire()} ; {tracage.demarrer()}", file=sys.stderr)
    nomenclature = load_nomenclature(args.nomenclature)
    r = classify_with_llm(args.libelle, args.city, nomenclature, provider, exemples=load_examples(args.nomenclature),
                          force_search=args.force_search, max_searches=args.max_searches,
                          max_results=args.max_results, prompt=prompt)
    tracage.vider()
    if r["error"]:  # ex. clé llm.lab absente du .env, réponse illisible
        print(f"Erreur : {r['error']}." + (f"\nRéponse brute du modèle :\n{r['raw_answer']}" if r["raw_answer"] else "")
              + (f"\nTrace : {r['trace_url']}" if r["trace_url"] else ""), file=sys.stderr)
        return 1

    result = {"code": r["code"], "libelle": nomenclature[r["code"]], "confiance": r["confidence"],
              "justification": r["justification"]}
    # Indique le fournisseur de recherche, si le modèle a lancé une recherche web et
    # détaille chaque recherche (requête, moteurs utilisés ou en échec, URLs des
    # résultats retenus).
    result["recherche_web"] = {
        "fournisseur": provider,
        "obligatoire": args.force_search,
        "lancee": bool(r["searches"]),
        "recherches": r["searches"],
    }
    result["consommation"] = {
        "appels_modele": r["calls"], "tokens": r["tokens"],
        "tokens_prompt": r["prompt_tokens"], "tokens_reponse": r["completion_tokens"],
        "duree_s": r["duration_s"], "inference_s": r["inference_s"],
        "recherche_s": r["search_s"],
    }
    result["prompt"] = prompt.info()
    result["trace_langfuse"] = r["trace_url"]

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
