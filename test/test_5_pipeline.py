"""Pipeline avec de vrais appels (PAYANT), dans le dossier de test du S3. Les mêmes vérifications tournent
avec un faux LLM dans test_0_hors_reseau.py."""

import pytest

import outils
from llm.classification import CONFIANCES, classify_with_llm
from outils import CODE_ATTENDU, COMMUNE_TEST, ENSEIGNE_TEST

pytestmark = pytest.mark.reel


@pytest.mark.prerequis("04", "11", "12", "13", "L2")
def test_14_enseigne_connue(nomenclature, exemples, prompt, garde):
    r = classify_with_llm(ENSEIGNE_TEST, COMMUNE_TEST, nomenclature, "serper", exemples=exemples, force_search=True, prompt=prompt)
    assert not r["error"], f"{r['error']}\nréponse brute : {r['raw_answer']}"
    outils.verifier_recherches(r["searches"])
    assert r["code"] in nomenclature
    assert r["confidence"] in CONFIANCES, f"confiance absente ou invalide : {r['confidence']!r}"
    assert str(r["justification"]).strip(), "justification vide"
    vides = [c for c in ("tokens", "prompt_tokens", "completion_tokens", "duration_s", "inference_s", "search_s") if not r[c] > 0]
    assert not vides, f"mesures vides : {vides}"
    assert r["prompt_version"] == prompt.version
    garde.resultat_14 = f"{ENSEIGNE_TEST} ({COMMUNE_TEST}) codé {r['code']} « {nomenclature[r['code']]} », confiance {r['confidence']}" + (
        ", comme attendu." if r["code"] == CODE_ATTENDU else f", au lieu de {CODE_ATTENDU} (voir l'alerte).")
    if r["code"] != CODE_ATTENDU:
        garde.alertes.append(f"{ENSEIGNE_TEST} ({COMMUNE_TEST}) codé {r['code']} « {nomenclature[r['code']]} » au lieu de {CODE_ATTENDU} "
                             f"« {nomenclature[CODE_ATTENDU]} », confiance {r['confidence']} : {r['justification']}")


@pytest.mark.prerequis("04", "06", "11", "12", "13", "14", "run_complet", "reprise", "jeu_de_donnees")
def test_15_petit_run_complet(banc, run_complet):
    outils.verifier_run_complet(banc, run_complet)


@pytest.mark.prerequis("15")
def test_16_reprise(banc):
    outils.verifier_reprise(banc)


@pytest.mark.prerequis("15", "cache")
def test_17_cache(banc, run_complet):
    outils.verifier_cache(banc, run_complet)
