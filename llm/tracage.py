"""
tracage.py : traces Langfuse de la classification, une trace par couple (libellé, commune).

CE QUE MONTRE UNE TRACE (dans l'interface de Langfuse)
    classification (agent)          entrée : libellé et commune ; sortie : code, confiance, justification
      ├─ appel au modèle (generation)   messages complets envoyés au modèle (prompt, demandes d'outil,
      │                                 résultats de recherche), outils proposés, réponse, tokens, durée
      ├─ web_search (tool)              requête et nombre de résultats demandés ; sortie : le texte exact
      │                                 renvoyé au modèle, et le détail (titres, URL, extraits, crédits,
      │                                 tentatives) ; niveau ERROR si le fournisseur n'a pas pu répondre :
      │                                 le couple s'arrête alors là, et sa trace est au niveau ERROR
      ├─ appel au modèle (generation)   …
      …
    Les traces d'un run forment une session dont l'identifiant est le run_id. Chaque appel au modèle est
    relié à la version du prompt Langfuse utilisée (llm/prompt.py).

ACTIVATION
    Les traces partent si LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY et LANGFUSE_BASE_URL sont définies, et
    que LANGFUSE_TRACING_ENABLED ne vaut pas false. Sinon, les fonctions de ce module ne font rien.
    LANGFUSE_SAMPLE_RATE (entre 0 et 1, lue par le SDK) ne trace qu'une partie des couples.
    Une erreur de traçage ne fait jamais échouer un couple : elle est signalée une fois, sur stderr.

UTILISATION (dans le pipeline)
    with couple(libelle, commune, run_id, prompt) as trace:      # llm/classification.py
        with generation(model, messages, tools, tool_choice) as g:   # llm/websearch.py, _create
            g.reponse(response)
        with recherche(requete, n, fournisseur) as r:              # llm/websearch.py, web_search
            r.resultat(texte, details)
        trace.update(output=...)
    trace.trace_url : lien vers la trace (colonne llm_trace_url de la sortie)
    vider() : envoie les traces en attente (fin de run)
"""

import base64
import json
import os
import sys
import threading
import urllib.request
from contextlib import ExitStack, contextmanager

from dotenv import load_dotenv

load_dotenv()  # les clés LANGFUSE_* (aussi pour « uv run -m llm.prompt », qui n'importe pas websearch)

VARIABLES =("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")

_client = None  # client Langfuse, créé au premier usage (None : clés absentes)
_verrou = threading.Lock()
_coupe = False  # traçage coupé pour cette session (Langfuse injoignable au démarrage)
_projet: str | None = None  # identifiant du projet Langfuse, pour les liens vers les traces
_signale = False  # une erreur de traçage n'est signalée qu'une fois


def configure() -> bool:
    """Les trois variables LANGFUSE_* sont-elles définies ?"""
    return all(os.getenv(v, "").strip() for v in VARIABLES)


def manquantes() -> list[str]:
    return [v for v in VARIABLES if not os.getenv(v, "").strip()]


def traces_demandees() -> bool:
    return os.getenv("LANGFUSE_TRACING_ENABLED", "true").strip().lower() not in ("false", "0", "non", "no")


def client():
    """Le client Langfuse (créé une fois), ou None si les clés sont absentes. Sert aussi aux prompts."""
    global _client
    if _client is None and configure():
        with _verrou:
            if _client is None:
                from langfuse import Langfuse
                _client = Langfuse(public_key=os.environ["LANGFUSE_PUBLIC_KEY"].strip(),
                                   secret_key=os.environ["LANGFUSE_SECRET_KEY"].strip(),
                                   base_url=os.environ["LANGFUSE_BASE_URL"].strip().rstrip("/"),
                                   tracing_enabled=traces_demandees())
    return _client


def actif() -> bool:
    """Les traces partent-elles ?"""
    return not _coupe and traces_demandees() and client() is not None


def base_url() -> str:
    return os.environ["LANGFUSE_BASE_URL"].strip().rstrip("/")


def projet() -> dict:
    """Le projet Langfuse des clés ({"id", "name", …}), lu dans le JSON de l'API publique.

    Pas par client().api.projects.get() : le serveur du SSP Cloud (3.132) ne renvoie pas le champ
    "organization", que le modèle du SDK 4 exige, et la lecture échoue alors à la validation.
    Lève une exception si Langfuse ne répond pas ou refuse les clés."""
    cles = f"{os.environ['LANGFUSE_PUBLIC_KEY'].strip()}:{os.environ['LANGFUSE_SECRET_KEY'].strip()}"
    requete = urllib.request.Request(f"{base_url()}/api/public/projects",
                                     headers={"Authorization": "Basic " + base64.b64encode(cles.encode()).decode()})
    with urllib.request.urlopen(requete, timeout=20) as reponse:
        projets = json.load(reponse).get("data") or []
    if not projets:
        raise LookupError("aucun projet pour ces clés")
    return projets[0]


def demarrer() -> str:
    """À appeler une fois, avant la passe LLM (thread principal) : vérifie que Langfuse répond et lit
    l'identifiant du projet (liens vers les traces). Renvoie une ligne pour le journal du run."""
    global _coupe, _projet
    if not traces_demandees():
        return "traces Langfuse : désactivées (LANGFUSE_TRACING_ENABLED)"
    if not configure():
        return f"traces Langfuse : aucune ({', '.join(manquantes())} absente(s))"
    try:
        _projet = projet()["id"]
    except Exception as e:  # Langfuse injoignable ou clés refusées : le run continue sans traces
        _coupe = True
        return f"ATTENTION : Langfuse ne répond pas ({type(e).__name__}: {e}) : pas de traces pour cette session"
    return f"traces Langfuse : {base_url()} (session = identifiant du run)"


def trace_url(trace_id: str | None) -> str | None:
    if not (trace_id and _projet):
        return None
    return f"{base_url()}/project/{_projet}/traces/{trace_id}"


def vider() -> None:
    """Envoie les traces en attente (fin d'un run). Sans effet si Langfuse n'est pas configuré."""
    if _client is not None and not _coupe:
        try:
            _client.flush()
        except Exception as e:
            _signaler(e)


def _signaler(e: Exception) -> None:
    global _signale
    if not _signale:
        _signale = True
        print(f"ATTENTION : erreur de traçage Langfuse, ignorée ({type(e).__name__}: {e})", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------------------
# Observations
# --------------------------------------------------------------------------------------
class Observation:
    """Enveloppe d'une observation Langfuse (ou de rien, si le traçage est coupé) : ses méthodes
    n'échouent jamais."""

    def __init__(self, obs=None):
        self._obs = obs
        self.trace_id = getattr(obs, "trace_id", None)
        self.trace_url = trace_url(self.trace_id)

    def update(self, **kwargs) -> None:
        if self._obs is not None:
            try:
                self._obs.update(**kwargs)
            except Exception as e:
                _signaler(e)

    def reponse(self, response) -> None:
        """Appel au modèle : réponse et tokens."""
        if self._obs is None:
            return
        message = response.choices[0].message
        usage = getattr(response, "usage", None)
        self.update(output=en_dict(message),
                    usage_details={"input": getattr(usage, "prompt_tokens", 0) or 0,
                                   "output": getattr(usage, "completion_tokens", 0) or 0})

    def resultat(self, texte: str, details: dict) -> None:
        """Recherche web : texte renvoyé au modèle et détail (moteurs, résultats, crédits, durée, tentatives).
        Une recherche en échec (clé "erreur") n'envoie rien au modèle : websearch relance l'exception, et
        l'observation passe au niveau ERROR."""
        erreur = details.get("erreur")
        cles = ("moteurs_utilises", "moteurs_en_echec", "credits", "duree_s", "tentatives", "erreurs_precedentes")
        self.update(output={"texte_pour_le_modele": texte, "resultats": details.get("resultats", [])},
                    metadata={k: details.get(k) for k in cles if k in details},
                    **({"level": "WARNING", "status_message": erreur} if erreur else {}))


@contextmanager
def _observation(**kwargs):
    """Observation Langfuse, enfant de l'observation courante du thread. Une exception du bloc est
    notée (niveau ERROR) puis relancée."""
    if not actif():
        yield Observation()
        return
    with ExitStack() as pile:
        try:
            obs = Observation(pile.enter_context(client().start_as_current_observation(**kwargs)))
        except Exception as e:
            _signaler(e)
            obs = Observation()
        try:
            yield obs
        except Exception as e:
            obs.update(level="ERROR", status_message=f"{type(e).__name__}: {e}")
            raise


@contextmanager
def couple(libelle: str, commune: str, run_id: str | None = None, prompt=None, tags=(), metadata: dict | None = None):
    """Observation racine d'un couple : une trace, dans la session du run. `prompt` : objet Prompt de
    llm/prompt.py ; s'il vient de Langfuse, chaque appel au modèle est relié à sa version."""
    if not actif():
        yield Observation()
        return
    with ExitStack() as pile:
        try:
            from langfuse import propagate_attributes
            pile.enter_context(propagate_attributes(
                session_id=run_id, trace_name="classification", tags=[t for t in tags if t] or None,
                prompt=getattr(prompt, "langfuse", None)))
        except Exception as e:
            _signaler(e)
        with _observation(name="classification", as_type="agent", input={"libelle": libelle, "commune": commune},
                          metadata=metadata) as obs:
            yield obs


def generation(model: str, messages: list, tools: list | None = None, tool_choice: str | None = None):
    """Un appel au modèle. Les messages sont recopiés tels qu'envoyés (la liste change ensuite)."""
    entree = {"messages": [en_dict(m) for m in messages]}
    if tools:
        entree["tools"] = tools
    return _observation(name="appel au modèle", as_type="generation", model=model, input=entree,
                        model_parameters={"tool_choice": tool_choice or "auto"})


def recherche(requete: str, nb_resultats: int, fournisseur: str):
    """Une recherche web (outil web_search)."""
    return _observation(name="web_search", as_type="tool", input={"query": requete, "num_results": nb_resultats},
                        metadata={"fournisseur": fournisseur})


def refus(arguments: str, texte: str, motif: str = "nombre maximal de recherches atteint") -> None:
    """Une recherche refusée, sans appel au fournisseur : au-delà du maximum, ou requête vide."""
    with _observation(name="web_search", as_type="tool", input=arguments, output=texte, level="WARNING",
                      status_message=motif):
        pass


def en_dict(message):
    """Message OpenAI (objet du SDK ou dictionnaire) -> dictionnaire sérialisable."""
    if hasattr(message, "model_dump"):
        return message.model_dump(exclude_none=True)
    if isinstance(message, dict):
        return message
    # objet simple (faux modèle des tests) : attributs utiles seulement
    sortie = {"role": getattr(message, "role", "assistant"), "content": getattr(message, "content", None)}
    appels = getattr(message, "tool_calls", None)
    if appels:
        sortie["tool_calls"] = [{"id": getattr(a, "id", None), "type": "function",
                                 "function": {"name": a.function.name, "arguments": a.function.arguments}}
                                for a in appels]
    return sortie
