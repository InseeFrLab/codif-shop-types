"""llm.lab et le modèle. Les tests 10 et 11 consomment quelques tokens."""

import difflib
import json
import os
import time

import openai
import pytest

import llm.websearch
from llm.client import get_client


@pytest.fixture(scope="module")
def client():
    """Le client du pipeline, sans nouvelle tentative : elle masquerait un premier délai dépassé."""
    return get_client().with_options(max_retries=0)


@pytest.fixture(scope="module")
def modeles(client):
    return [m.id for m in client.with_options(timeout=30).models.list()]


def demander(client, question: str, **options):
    """Un appel par le point de passage du pipeline, donc compté et plafonné."""
    try:
        return llm.websearch._create(client, None, model=os.environ["LLM_LAB_MODEL"],
                                     messages=[{"role": "user", "content": question}], **options)
    except openai.APITimeoutError:
        pytest.fail(f"pas de réponse avant le délai maximal ({client.timeout:.0f} s, LLM_LAB_TIMEOUT)", pytrace=False)
    except openai.APIError as e:
        pytest.fail(f"llm.lab refuse l'appel : {type(e).__name__}: {e}", pytrace=False)


def decrire(reponse) -> str:
    """De quoi comprendre une réponse vide ou sans appel d'outil."""
    choix = reponse.choices[0]
    reste = choix.message.model_extra or {}
    raisonnement = reste.get("reasoning") or reste.get("reasoning_content") or ""
    return f"finish_reason={choix.finish_reason}, contenu={(choix.message.content or '')[:200]!r}, raisonnement={raisonnement[:200]!r}"


@pytest.mark.reseau
@pytest.mark.prerequis("01_identifiants_llm_lab")
def test_08_serveur_et_cle(request):
    try:
        assert request.getfixturevalue("modeles"), "la liste des modèles est vide"
    except openai.AuthenticationError as e:
        pytest.fail(f"clé LLM_LAB_API_KEY refusée : {e}", pytrace=False)
    except openai.PermissionDeniedError as e:
        pytest.fail(f"clé reconnue, mais liste des modèles interdite : {e}", pytrace=False)
    except openai.APIError as e:
        pytest.fail(f"llm.lab ne répond pas ({os.getenv('LLM_LAB_BASE_URL') or 'adresse par défaut'}) : {type(e).__name__}: {e}", pytrace=False)


@pytest.mark.reseau
@pytest.mark.prerequis("08")
def test_09_modele_disponible(modeles):
    voulu = os.environ["LLM_LAB_MODEL"]
    if voulu not in modeles:
        proches = difflib.get_close_matches(voulu, modeles, n=3, cutoff=0.4)
        pytest.fail(f"LLM_LAB_MODEL={voulu} absent de llm.lab (ou sans droit d'accès). Proches : {proches}. Disponibles : {sorted(modeles)}", pytrace=False)


@pytest.mark.reel
@pytest.mark.prerequis("01", "03", "04", "05", "06", "07", "09", "12_cle", "L1", "L2")  # premier appel payant
def test_10_appel_minimal(client):
    debut = time.monotonic()
    # Pas de max_tokens, comme le pipeline : un modèle qui raisonne y laisserait sa réponse.
    reponse = demander(client, "Réponds uniquement par le mot : bonjour")
    assert time.monotonic() - debut < client.timeout
    assert (reponse.choices[0].message.content or "").strip(), f"réponse vide : {decrire(reponse)}"
    assert reponse.usage, "la réponse ne donne pas le décompte des tokens"
    assert reponse.usage.prompt_tokens > 0 and reponse.usage.completion_tokens > 0, reponse.usage


@pytest.mark.reel
@pytest.mark.prerequis("10")
def test_11_outil_obligatoire(client, garde):
    """Un serveur qui ignore tool_choice répond sans erreur : il faut regarder l'appel d'outil lui-même.
    La question n'appelle aucune recherche, pour que seul le réglage puisse la déclencher."""
    options = {"tools": llm.websearch.TOOLS, "tool_choice": "required"}
    reponse = demander(client, "Dis bonjour.", **options)
    if not reponse.choices[0].message.tool_calls:
        premiere = decrire(reponse)
        reponse = demander(client, "Cherche sur le web : MK2 Paris. Utilise l'outil web_search.", **options)
        assert reponse.choices[0].message.tool_calls, (
            f"aucun appel d'outil malgré tool_choice=\"required\" : réglage ignoré, ou appel mal lu par le serveur.\n"
            f"1re réponse : {premiere}\n2e réponse : {decrire(reponse)}")
        garde.alertes.append("tool_choice=\"required\" n'est pas garanti : le modèle ne cherche que si le prompt le demande "
                             "(des lignes pourraient être codées sans recherche web)")
    appel = reponse.choices[0].message.tool_calls[0].function
    assert appel.name == "web_search"
    # Requête vide permise : il n'y a rien à chercher dans « Dis bonjour. » (le test 14 vérifie une vraie recherche)
    assert "query" in json.loads(appel.arguments), f"appel d'outil sans requête : {appel.arguments}"
