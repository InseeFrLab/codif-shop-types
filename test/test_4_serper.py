"""Serper : clé, crédit restant, forme des résultats. Une seule vraie recherche pour les tests 12 et 13."""

import pytest

from common.search_providers import RechercheIndisponible
from outils import SEUIL_CREDIT, lire_credit


@pytest.mark.reseau
@pytest.mark.prerequis("01_identifiants_serper")
def test_12_cle_et_credit(garde):
    """Cette lecture est gratuite mais son adresse n'est pas documentée : seule la vraie recherche
    (test_12_recherche) fait foi pour la clé."""
    statut, credit = lire_credit()
    garde.credit_lu, garde.credit_debut = True, credit
    if credit is None:
        garde.alertes.append(f"crédit Serper illisible (HTTP {statut}) : clé refusée, ou adresse changée ; à vérifier sur https://serper.dev")
        return
    assert credit > 0, "crédit Serper épuisé"
    if credit < SEUIL_CREDIT:
        garde.alertes.append(f"crédit Serper bas : {credit} (seuil {SEUIL_CREDIT})")


@pytest.mark.reel
@pytest.mark.prerequis("10")  # donc aussi les accès gratuits, dont test_12_cle_et_credit
def test_12_recherche(request):
    try:
        trouve = request.getfixturevalue("recherche_serper")
    except RechercheIndisponible as e:  # search_serper traduit les erreurs réseau et HTTP
        pytest.fail(f"recherche Serper impossible : {e}", pytrace=False)
    assert trouve["resultats"], "la recherche « MK2 Paris » ne donne aucun résultat"


@pytest.mark.reel
@pytest.mark.prerequis("12")
def test_13_forme_des_resultats(recherche_serper):
    resultats = recherche_serper["resultats"]
    for r in resultats:
        assert r["titre"].strip() and r["url"].startswith("http"), f"titre ou adresse manquant : {r}"
    assert any(r["extrait"].strip() for r in resultats), "aucun résultat n'a d'extrait"
