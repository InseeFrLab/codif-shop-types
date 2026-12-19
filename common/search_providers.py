"""
search_providers.py : les fournisseurs de recherche web utilisables par websearch.py.

PRINCIPE
    Chaque fournisseur est une fonction search_xxx(query, max_results) qui
    interroge un service de recherche et renvoie TOUJOURS le même format :

        {
          "resultats": [{"titre", "url", "extrait", "moteurs": [...]}],
          "moteurs_utilises": [...],                       # moteurs qui ont répondu
          "moteurs_en_echec": [{"moteur", "raison"}],      # moteurs en échec
        }

    Quand le service ne peut pas répondre, la fonction lève RechercheIndisponible, avec
    reessayer=True pour une panne passagère (connexion impossible ou coupée, délai dépassé, erreur
    5xx, 408, 425 ou 429, réponse illisible, aucun moteur SearXNG n'a répondu) et reessayer=False
    pour une erreur définitive (crédits épuisés, clé refusée, autre 4xx, adresse ou en-tête de la
    requête invalide). websearch.py réessaie les pannes passagères, puis abandonne le couple : le modèle ne
    reçoit jamais d'erreur de recherche, il ne répond donc jamais sans résultats de recherche.

FOURNISSEURS
    - searxng : méta-moteur installé en local (./common/setup_searxng.sh), gratuit,
                interroge plusieurs moteurs mais ceux-ci peuvent te bloquer.
    - serper  : API payante (https://serper.dev), résultats de Google
                uniquement, plus fiable. Nécessite SERPER_API_KEY dans le .env.

CHOIX DU FOURNISSEUR (par ordre de priorité)
    1. l'option --search-provider de classify.py
    2. la variable SEARCH_PROVIDER du .env
    3. "searxng" par défaut

AJOUTER UN FOURNISSEUR
    Écrire une fonction search_xxx au format ci-dessus, qui lève RechercheIndisponible quand le
    service ne répond pas (voir _requete et _json), l'ajouter au dictionnaire PROVIDERS en bas du
    fichier (et, si besoin, ses prérequis dans check_provider, sa page d'état dans STATUTS).
"""

import os

import requests
from dotenv import load_dotenv

# Lit le fichier .env pour remplir les variables d'environnement.
load_dotenv()

DEFAULT_PROVIDER = "searxng"

# Page d'état publique du service, citée quand une panne arrête la passe LLM.
STATUTS = {"serper": "https://serper.betteruptime.com/"}


class RechercheIndisponible(Exception):
    """Le fournisseur de recherche n'a pas pu répondre.

    `reessayer` : True pour une panne passagère (réseau, délai dépassé, erreur 5xx, 429, réponse
    illisible), qui vaut la peine d'une nouvelle tentative ; False pour une erreur définitive
    (crédits épuisés, clé refusée, autre 4xx). `details` : rempli par websearch._search (trace de
    la recherche, avec toutes ses tentatives) ; `recherches` : par websearch.run_agent (recherches
    du couple, celle-ci comprise).
    """

    def __init__(self, raison: str, reessayer: bool = False):
        super().__init__(raison)
        self.raison = raison
        self.reessayer = reessayer
        self.details: dict | None = None
        self.recherches: list[dict] = []


# Erreurs réseau passagères (une nouvelle tentative peut réussir) ; les autres erreurs de requests (adresse ou
# en-tête invalides : configuration) sont définitives.
ERREURS_PASSAGERES = (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                      requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError)
STATUTS_PASSAGERS = (408, 425, 429)  # en plus des 5xx


def _requete(envoi) -> requests.Response:
    """Envoie la requête (`envoi()`) et vérifie la réponse HTTP : lève RechercheIndisponible sinon."""
    try:
        r = envoi()
    except requests.RequestException as e:  # délai dépassé, connexion refusée ou coupée, adresse invalide...
        raise RechercheIndisponible(f"{type(e).__name__}: {e}", reessayer=isinstance(e, ERREURS_PASSAGERES)) from e
    if r.status_code >= 400:
        corps = " ".join((r.text or "").split())[:200]
        passagere = r.status_code >= 500 or r.status_code in STATUTS_PASSAGERS
        raise RechercheIndisponible(f"HTTP {r.status_code}" + (f" : {corps}" if corps else ""), reessayer=passagere)
    return r


def _json(r: requests.Response) -> dict:
    """Corps JSON de la réponse ; une page non JSON (proxy, page d'erreur) est une panne passagère."""
    try:
        data = r.json()
    except ValueError as e:  # requests.JSONDecodeError en dérive
        debut = " ".join((r.text or "").split())[:200]
        raise RechercheIndisponible(f"réponse illisible (pas du JSON) : {debut!r}", reessayer=True) from e
    if not isinstance(data, dict):
        raise RechercheIndisponible(f"réponse inattendue : {str(data)[:200]!r}", reessayer=True)
    return data


def search_searxng(query: str, max_results: int) -> dict:
    """Interroge l'instance SearXNG locale (adresse : SEARXNG_URL dans le .env)."""
    url = os.getenv("SEARXNG_URL", "http://127.0.0.1:8888")
    # SearXNG est appelé comme une API web ; format=json demande une réponse JSON.
    r = _requete(lambda: requests.get(
        f"{url}/search",
        params={"q": query, "format": "json"},
        timeout=15,
    ))
    data = _json(r)

    all_results = data.get("results", [])
    if not all_results and data.get("unresponsive_engines"):  # aucun moteur n'a répondu : ce n'est pas « aucun résultat »
        echecs = ", ".join(f"{moteur} ({raison})" for moteur, raison in data["unresponsive_engines"])
        raise RechercheIndisponible(f"aucun moteur n'a répondu : {echecs}"[:300], reessayer=True)

    return {
        # On ne garde que les N premiers résultats.
        "resultats": [
            {
                "titre": res.get("title", ""),
                "url": res.get("url", ""),
                "extrait": res.get("content", ""),
                "moteurs": res.get("engines", []),
            }
            for res in all_results[:max_results]
        ],
        # SearXNG interroge plusieurs moteurs ; chaque résultat indique ceux qui l'ont
        # trouvé (champ "engines"). On en déduit les moteurs qui ont réellement répondu.
        "moteurs_utilises": sorted(
            {engine for res in all_results for engine in res.get("engines", [])}
        ),
        # "unresponsive_engines" : liste de [moteur, raison] (ex. ["duckduckgo", "CAPTCHA"]).
        "moteurs_en_echec": [
            {"moteur": engine, "raison": reason}
            for engine, reason in data.get("unresponsive_engines", [])
        ],
    }


def search_serper(query: str, max_results: int) -> dict:
    """Interroge l'API Serper (résultats Google). Clé : SERPER_API_KEY dans le .env."""
    r = _requete(lambda: requests.post(
        "https://google.serper.dev/search",
        headers={
            "X-API-KEY": os.environ["SERPER_API_KEY"],
            "Content-Type": "application/json",
        },
        json={
            "q": query,
            "num": max_results,
            # Pays et langue des résultats : France / français par défaut, car les
            # enseignes sont françaises. Modifiable via SERPER_GL / SERPER_HL.
            "gl": os.getenv("SERPER_GL", "fr"),
            "hl": os.getenv("SERPER_HL", "fr"),
        },
        timeout=15,
    ))
    data = _json(r)
    # Réponse d'erreur de Serper, avec un code 200 : {"message": ..., "statusCode": ...} sans résultats.
    if "organic" not in data and data.get("message"):
        raise RechercheIndisponible(f"réponse d'erreur de Serper : {str(data['message'])[:200]}", reessayer=True)

    # "organic" contient les résultats de recherche classiques (hors encadrés).
    organic = data.get("organic", [])[:max_results]

    out = {
        "resultats": [
            {
                "titre": res.get("title", ""),
                "url": res.get("link", ""),
                "extrait": res.get("snippet", ""),
                "moteurs": ["google"],  # Serper ne renvoie que des résultats Google
            }
            for res in organic
        ],
        "moteurs_utilises": ["google"] if organic else [],
        "moteurs_en_echec": [],
    }
    # Nombre de crédits Serper consommés par cette requête (suivi du budget).
    if "credits" in data:
        out["credits"] = data["credits"]
    return out


# Les fournisseurs disponibles : nom -> fonction de recherche.
PROVIDERS = {
    "searxng": search_searxng,
    "serper": search_serper,
}


def resolve_provider(cli_value: str | None = None) -> str:
    """Détermine le fournisseur : option CLI, sinon SEARCH_PROVIDER, sinon searxng."""
    return (cli_value or os.getenv("SEARCH_PROVIDER") or DEFAULT_PROVIDER).strip().lower()


def check_provider(name: str) -> None:
    """Vérifie que le fournisseur existe et que ses prérequis sont là.

    Lève ValueError avec un message clair sinon, pour échouer tout de suite plutôt
    qu'après un appel au modèle.
    """
    if name not in PROVIDERS:
        raise ValueError(
            f"fournisseur de recherche inconnu : {name!r} "
            f"(choix possibles : {', '.join(PROVIDERS)})"
        )
    if name == "serper" and not os.getenv("SERPER_API_KEY"):
        raise ValueError("SERPER_API_KEY est absente ou vide dans le .env")
