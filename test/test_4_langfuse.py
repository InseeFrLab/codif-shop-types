"""Langfuse : clés acceptées, et prompt de classification étiqueté production (lu par défaut par run.py).
Gratuit : lectures seulement, aucune trace."""

import os

import pytest

from llm import prompt as P
from llm import tracage
from llm.classification import build_prompt

pytestmark = pytest.mark.reseau


@pytest.mark.prerequis("01_identifiants_langfuse")
def test_L1_langfuse_repond():
    """Les clés sont acceptées et désignent un projet (c'est aussi ce que lit un run pour les liens des traces)."""
    try:
        projet = tracage.projet()
    except Exception as e:  # 401 : clés refusées
        pytest.fail(f"Langfuse ne répond pas ou refuse les clés ({os.environ['LANGFUSE_BASE_URL']}) : "
                    f"{type(e).__name__}: {e}", pytrace=False)
    assert projet.get("id"), projet


@pytest.mark.prerequis("L1")
def test_L2_prompt_production(garde):
    """Le prompt que lira le run existe, contient les variables et les consignes attendues, et se remplit."""
    try:
        prompt = P.charger("langfuse")
    except SystemExit as e:
        pytest.fail(f"{e}\nPremier envoi : uv run -m llm.prompt publier", pytrace=False)
    texte = build_prompt("MK2", "PARIS", {"621": "Cinéma"}, force_search=True, prompt=prompt)
    assert "MK2" in texte and "621;Cinéma" in texte
    if prompt.empreinte != P.lire_fichier().empreinte:
        garde.alertes.append(f"la copie locale du prompt diffère de la version {prompt.version} (production) de Langfuse : "
                             "uv run -m llm.prompt tirer, puis commiter la copie")
