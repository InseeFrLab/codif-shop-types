"""
websearch.py : donne un outil de recherche web à ton LLM llm.lab.

PRINCIPE (function calling)
    llm.lab n'a pas d'outil de recherche web. On le fournit nous-mêmes :
      1. On décrit au modèle un outil "web_search" (variable TOOLS).
      2. Si le modèle juge qu'il a besoin du web, il ne répond pas directement :
         il demande d'appeler l'outil avec une requête (un "tool call").
      3. Notre code exécute la recherche (fonction web_search), avec le
         fournisseur choisi (SearXNG ou Serper, voir search_providers.py),
         puis renvoie les résultats au modèle.
      4. Le modèle rédige sa réponse finale en s'appuyant sur ces résultats.
    Cette boucle est dans la fonction run_agent().

STRUCTURE DU FICHIER
    - build_tools : la description de l'outil, lue par le modèle (TOOLS : avec les valeurs par défaut)
    - web_search  : la recherche : appelle le fournisseur et met en forme
    - run_agent   : la boucle messages -> outil -> réponse finale

PRÉREQUIS
    - Le fichier .env doit contenir LLM_LAB_API_KEY, LLM_LAB_BASE_URL et
      LLM_LAB_MODEL.
    - Selon le fournisseur de recherche (variable SEARCH_PROVIDER du .env) :
        * searxng : SearXNG doit tourner (./common/setup_searxng.sh ; vérification :
          curl http://127.0.0.1:8888/healthz doit répondre "OK") ;
        * serper  : SERPER_API_KEY doit être renseignée dans le .env.

UTILISATION
    Ce module est une bibliothèque, il n'a pas de commande propre. Exemple :
        from websearch import run_agent
        reponse, recherches = run_agent(
            [{"role": "user", "content": "Ta question"}],
            provider="serper",  # optionnel : sinon SEARCH_PROVIDER, sinon searxng
        )
    Pour la classification d'enseignes, voir classify.py.
    Quand le modèle fait une recherche, la ligne "[tool] web_search(...)" est
    affichée dans le terminal (sur stderr) ; si elle n'apparaît pas, le modèle
    a répondu sans chercher.

PANNE DU FOURNISSEUR DE RECHERCHE
    Une recherche qui échoue sur une panne passagère est retentée (ATTENTES_RECHERCHE). Si elle
    échoue encore, ou sur une erreur définitive (crédits, clé), run_agent lève
    RechercheIndisponible : le couple s'arrête là, sans autre appel au modèle. Le modèle ne reçoit
    donc jamais d'erreur de recherche et ne répond jamais sans les résultats qu'il a demandés.

TRACES
    Chaque appel au modèle (_create) et chaque recherche (web_search, ou recherche refusée) est une
    observation Langfuse, enfant de la trace du couple ouverte par classification.py (voir tracage.py).
"""

import json
import os
import sys
import time

from dotenv import load_dotenv

from llm import tracage
from llm.client import get_client  # le client OpenAI configuré pour llm.lab (client.py)
from common.search_providers import PROVIDERS, RechercheIndisponible, check_provider, resolve_provider

# Lit le fichier .env pour remplir les variables d'environnement.
load_dotenv()

# Valeurs par défaut des limites de recherche, réglables à chaque run (--max-searches, --max-results).
MAX_SEARCHES = 3  # recherches par enseigne ; ensuite, le modèle doit répondre (pas de boucle sans fin)
MAX_RESULTS = 10  # résultats que le modèle peut demander pour une recherche (Serper n'en renvoie pas plus)
DEFAULT_RESULTS = 5  # résultats d'une recherche quand le modèle ne précise rien
# Attentes (secondes) avant chaque nouvelle tentative d'une recherche en panne passagère : 3 tentatives
# au plus. Les tests hors réseau les mettent à 0.
ATTENTES_RECHERCHE = (2, 10)

# Description de l'outil, envoyée au modèle à chaque requête. C'est ce texte qui
# permet au modèle de savoir quand et comment utiliser l'outil : la "description"
# est donc importante, tu peux la modifier pour influencer son comportement.
def build_tools(max_results: int = MAX_RESULTS) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "Recherche sur le web des informations récentes ou que tu ne connais pas. "
                    "Renvoie une liste de résultats (titre, url, extrait)."
                ),
                # Les arguments que le modèle fournit : la requête, et s'il le souhaite le nombre de résultats.
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "Requête de recherche : le nom exact de l'enseigne suivi de "
                                "la ville, sans mot supplémentaire (pas de « activité », "
                                "« magasin », « entreprise »...). Exemple : MK2 Paris"
                            ),
                        },
                        "num_results": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": max_results,
                            "description": (
                                f"Nombre de résultats voulus, {max_results} au maximum "
                                f"(facultatif, {min(DEFAULT_RESULTS, max_results)} par défaut)."
                            ),
                        },
                    },
                    "required": ["query"],
                },
            },
        }
    ]


TOOLS = build_tools()
REFUS = "Recherche refusée : nombre maximal de recherches atteint."
REFUS_VIDE = "Recherche refusée : requête vide. Écris le nom de l'enseigne (suivi de la ville)."


def positive_int(text: str) -> int:
    """Type argparse de --max-searches et --max-results."""
    value = int(text)
    if value < 1:
        raise ValueError
    return value


def clean_num_results(value, max_results: int) -> int:
    """Nombre de résultats demandé par le modèle : DEFAULT_RESULTS s'il est absent ou invalide,
    ramené à `max_results` s'il le dépasse (le modèle peut ignorer le maximum annoncé)."""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        n = DEFAULT_RESULTS
    return min(n if n >= 1 else DEFAULT_RESULTS, max_results)


def web_search(
    query: str, provider: str | None = None, max_results: int = DEFAULT_RESULTS
) -> tuple[str, dict]:
    """Lance une recherche web et renvoie (texte, détails).

      - texte   : les résultats sous forme de texte compact, envoyé au modèle ;
      - détails : un dictionnaire décrivant la recherche (requête, nombre de résultats
                  demandés "nb_demandes", moteurs qui ont répondu, moteurs en échec, résultats retenus avec leur titre, URL
                  et extrait, durée "duree_s" en secondes, nombre de "tentatives"), pour garder une trace de ce
                  qui a été fait. Le modèle ne voit pas ce dictionnaire (il ne reçoit
                  que le texte).

    `provider` : "searxng" ou "serper" (sinon SEARCH_PROVIDER, sinon "searxng").
    Lève RechercheIndisponible (avec `details`) si le fournisseur n'a pas pu répondre.
    """
    provider = resolve_provider(provider)
    with tracage.recherche(query, max_results, provider) as trace:
        try:
            text, details = _search(query, provider, max_results)
        except RechercheIndisponible as e:
            trace.resultat("", e.details)  # puis l'observation passe au niveau ERROR
            raise
        trace.resultat(text, details)
    return text, details


def _search(query: str, provider: str, max_results: int) -> tuple[str, dict]:
    """La recherche elle-même (voir web_search), avec les nouvelles tentatives.

    Une panne passagère (RechercheIndisponible avec reessayer=True) est retentée après chaque
    attente de ATTENTES_RECHERCHE ; une erreur définitive, ou toute autre exception du fournisseur,
    ne l'est pas. Après le dernier échec : RechercheIndisponible, dont `details` porte "erreur",
    "definitive" et "tentatives". Une recherche réussie n'a jamais la clé "erreur" (les messages des
    tentatives ratées sont dans "erreurs_precedentes") : c'est elle qui marque une recherche en
    échec, dans les caches comme dans la sortie. Seules les Exception sont interceptées : un arrêt
    (Ctrl+C) ou le plafond des tests passent.
    """
    start = time.monotonic()
    details = {
        "requete": query,
        "nb_demandes": max_results,
        "moteurs_utilises": [],
        "moteurs_en_echec": [],
        "resultats": [],
    }
    echecs: list[str] = []
    for tentative in range(1, len(ATTENTES_RECHERCHE) + 2):
        details["tentatives"] = tentative
        try:
            # Le fournisseur renvoie toujours le même format (voir search_providers.py). Nom relu à
            # chaque tentative : les tests comptent chaque requête envoyée.
            found = PROVIDERS[provider](query, max_results)
            break
        except Exception as e:
            erreur = e if isinstance(e, RechercheIndisponible) else RechercheIndisponible(f"{type(e).__name__}: {e}")
            echecs.append(erreur.raison or type(e).__name__)
            if erreur.reessayer and tentative <= len(ATTENTES_RECHERCHE):
                time.sleep(ATTENTES_RECHERCHE[tentative - 1])
                continue
            details["erreur"] = echecs[-1]
            details["definitive"] = not erreur.reessayer
            if echecs[:-1]:
                details["erreurs_precedentes"] = echecs[:-1]
            details["duree_s"] = round(time.monotonic() - start, 2)  # tentatives et attentes comprises
            erreur.details = details
            if erreur is e:
                raise
            raise erreur from e

    if echecs:
        details["erreurs_precedentes"] = echecs
    details["duree_s"] = round(time.monotonic() - start, 2)  # attente du fournisseur (tentatives comprises)
    results = found["resultats"]
    details["moteurs_utilises"] = found["moteurs_utilises"]
    details["moteurs_en_echec"] = found["moteurs_en_echec"]
    if "credits" in found:  # fournisseurs payants : crédits consommés
        details["credits"] = found["credits"]
    details["resultats"] = [
        {"titre": res["titre"], "url": res["url"], "extrait": res["extrait"], "moteurs": res["moteurs"]}
        for res in results
    ]

    if not results:
        return "Aucun résultat.", details
    # Mise en forme : "[1] titre / url / extrait", séparés par une ligne vide.
    text = "\n\n".join(
        f"[{i}] {res['titre']}\n{res['url']}\n{res['extrait']}"
        for i, res in enumerate(results, 1)
    )
    return text, details


def _record_usage(stats: dict | None, response) -> None:
    """Cumule dans `stats` (si fourni) le nombre d'appels et les tokens (total, prompt, réponse)."""
    if stats is None:
        return
    stats["calls"] = stats.get("calls", 0) + 1
    usage = getattr(response, "usage", None)
    if usage is not None:
        for key, attr in (("tokens", "total_tokens"), ("prompt_tokens", "prompt_tokens"),
                          ("completion_tokens", "completion_tokens")):
            stats[key] = stats.get(key, 0) + (getattr(usage, attr, 0) or 0)


def _create(client, stats: dict | None, **kwargs):
    """Un appel au modèle, chronométré : le temps d'attente s'ajoute à stats["inference_s"]
    (même si l'appel échoue, par exemple après le délai maximal), l'usage à stats. Tracé dans Langfuse."""
    with tracage.generation(kwargs["model"], kwargs["messages"], kwargs.get("tools"), kwargs.get("tool_choice")) as trace:
        start = time.monotonic()
        try:
            response = client.chat.completions.create(**kwargs)
        finally:
            if stats is not None:
                stats["inference_s"] = stats.get("inference_s", 0.0) + time.monotonic() - start
        trace.reponse(response)
    _record_usage(stats, response)
    return response


def run_agent(
    messages: list[dict],
    provider: str | None = None,
    stats: dict | None = None,
    verbose: bool = True,
    websearch: bool = True,
    force_search: bool = False,
    max_searches: int = MAX_SEARCHES,
    max_results: int = MAX_RESULTS,
) -> tuple[str, list[dict]]:
    """Envoie une conversation au modèle, qui peut utiliser web_search.

    Renvoie un tuple (réponse, recherches) :
      - réponse    : le texte de la réponse finale du modèle ;
      - recherches : la liste des recherches web lancées, chacune sous la forme
                     du dictionnaire "détails" de web_search() (requête, moteurs,
                     résultats...). Liste vide si le modèle a répondu sans chercher.

    `messages` est l'historique au format OpenAI, par exemple
    [{"role": "user", "content": "..."}]. La liste est modifiée en place : les
    demandes d'outil et leurs résultats y sont ajoutés au fil des tours.

    `provider` : fournisseur de recherche ("searxng" ou "serper") ; sinon la
    variable SEARCH_PROVIDER du .env, sinon "searxng".

    `stats` (optionnel) : dictionnaire que la fonction remplit avec "calls" (nombre
    d'appels au modèle), "tokens", "prompt_tokens", "completion_tokens" (tokens consommés),
    "inference_s" (secondes passées à attendre le modèle) et "search_s" (secondes passées à
    attendre les recherches web). Sous charge, l'attente du modèle inclut la file de llm.lab.
    `verbose` : False supprime l'affichage "[tool] web_search(...)" (utile en parallèle).
    `websearch` : False appelle le modèle sans l'outil web_search (aucune recherche possible).
    `force_search` : True impose au moins une recherche (tool_choice="required" au premier
    appel, accepté par llm.lab). Sans effet si websearch=False.
    `max_searches` : nombre maximal de recherches ; les suivantes sont refusées et le modèle doit répondre.
    `max_results` : nombre maximal de résultats que le modèle peut demander pour une recherche.

    Si une recherche échoue (fournisseur en panne, voir _search), lève RechercheIndisponible, dont
    `recherches` contient les recherches du couple (celle-ci comprise) : le couple s'arrête là, sans
    autre appel au modèle, même si d'autres recherches étaient demandées dans le même tour. Une
    requête vide est refusée sans appeler le fournisseur : elle compte dans le maximum, mais n'est pas
    une recherche (absente de la liste renvoyée ; avec force_search, la recherche reste imposée).
    """
    client = get_client()
    model = os.environ["LLM_LAB_MODEL"]
    if not websearch:
        response = _create(client, stats, model=model, messages=messages)
        return response.choices[0].message.content or "", []

    provider = resolve_provider(provider)
    check_provider(provider)  # échoue tout de suite si la clé ou le nom est invalide
    searches: list[dict] = []  # le détail des recherches effectivement lancées
    n_vides = 0  # requêtes vides refusées : hors de `searches` (aucune recherche faite), mais dans le maximum

    tools = build_tools(max_results)
    while len(searches) + n_vides < max_searches:
        # On envoie la conversation + la description des outils disponibles.
        # Recherche imposée : tant qu'aucune recherche n'a été faite, tool_choice="required" oblige le
        # modèle à demander un outil. Sinon, on laisse le modèle décider (paramètre non envoyé).
        forced = {"tool_choice": "required"} if force_search and not searches else {}
        response = _create(client, stats, model=model, messages=messages, tools=tools, **forced)
        message = response.choices[0].message

        # Cas 1 : pas de demande d'outil -> c'est la réponse finale.
        if not message.tool_calls:
            return message.content or "", searches

        # Cas 2 : le modèle demande un ou plusieurs outils. On ajoute sa demande à
        # l'historique, puis on exécute chaque recherche et on ajoute le résultat
        # (role "tool", relié à la demande par son identifiant tool_call_id).
        messages.append(message)
        for call in message.tool_calls:
            if len(searches) + n_vides >= max_searches:  # plusieurs demandes dans le même tour : chacune attend une réponse
                messages.append({"role": "tool", "tool_call_id": call.id, "content": REFUS})
                tracage.refus(call.function.arguments, REFUS)
                continue
            args = json.loads(call.function.arguments)  # ex. {"query": "..."}
            num_results = clean_num_results(args.get("num_results"), max_results)
            query = str(args.get("query") or "").strip()
            if not query:  # erreur du modèle : rien à chercher ; compte dans le maximum (pas de boucle sans fin)
                n_vides += 1
                messages.append({"role": "tool", "tool_call_id": call.id, "content": REFUS_VIDE})
                tracage.refus(call.function.arguments, REFUS_VIDE, "requête vide")
                continue
            if verbose:
                print(f"[tool] web_search({query!r}, {num_results} résultats)", file=sys.stderr)
            try:
                text, details = web_search(query, provider, num_results)
            except RechercheIndisponible as e:
                # Fournisseur en panne : le couple s'arrête, le modèle ne répondra pas sans résultats.
                searches.append(e.details or {"requete": query, "erreur": e.raison, "tentatives": 1})
                if stats is not None:
                    stats["search_s"] = stats.get("search_s", 0.0) + (e.details or {}).get("duree_s", 0.0)
                e.recherches = searches
                raise
            searches.append(details)  # trace pour l'appelant ; le modèle ne la voit pas
            if stats is not None:
                stats["search_s"] = stats.get("search_s", 0.0) + details.get("duree_s", 0.0)
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": text}
            )
        # La boucle recommence : le modèle voit maintenant les résultats et peut
        # soit répondre, soit demander une nouvelle recherche.

    # Maximum de recherches atteint : on interdit les outils (tool_choice="none") pour forcer
    # le modèle à répondre avec ce qu'il a déjà trouvé.
    response = _create(client, stats, model=model, messages=messages, tools=tools, tool_choice="none")
    return response.choices[0].message.content or "", searches
