"""
conftest.py : organisation des tests du pipeline (liste et raisons : test/liste_des_tests.md).

    uv run pytest             hors réseau : configuration, et pipeline avec un faux LLM
    uv run pytest --reseau    + S3, liste des modèles, crédit Serper (gratuit)
    uv run pytest --reel      + vrais appels au LLM et à Serper, plafonnés (PAYANT) : avant chaque run

À lancer depuis la racine du dépôt. Un test dont un prérequis a échoué (ou a été sauté) est sauté :
rien n'est dépensé si, par exemple, le jeton S3 a expiré.
"""

import os
import signal
import sys
from datetime import datetime, timezone

import duckdb
import pytest

pytest.register_assert_rewrite("outils")

import outils  # noqa: E402  (importe run, donc charge le .env)
from common import s3  # noqa: E402
from common.search_providers import PROVIDERS, resolve_provider  # noqa: E402
from llm.classification import load_examples, load_nomenclature  # noqa: E402

NON_REMPLIS = pytest.StashKey[dict]()  # test -> cause, pour les tests en échec ou sautés
PREFIXE_SAUT = "prérequis non rempli : "

garde = outils.Garde(dict.fromkeys(outils.PLAFONDS, 0))
nettoyage_en_cours = False


# --------------------------------------------------------------------------------------
# Niveaux et garde-fou
# --------------------------------------------------------------------------------------
def pytest_addoption(parser):
    groupe = parser.getgroup("pipeline")
    groupe.addoption("--reseau", action="store_true", help="ajoute les tests réseau gratuits (S3, llm.lab, Serper)")
    groupe.addoption("--reel", action="store_true", help="tous les tests, vrais appels au LLM et à Serper compris (payant)")


def pytest_configure(config):
    config.stash[NON_REMPLIS] = {}
    for ligne in ("reseau: réseau, sans coût", "reel: vrais appels payants",
                  "prerequis(*debuts): tests (début du nom, sans test_) qui doivent avoir réussi"):
        config.addinivalue_line("markers", ligne)


def niveau(config) -> str:
    return "reel" if config.getoption("reel") else "reseau" if config.getoption("reseau") else "hors réseau"


def pytest_report_header(config):
    plafonds = ", ".join(f"{n} {quoi}" for quoi, n in outils.PLAFONDS.items())
    return f"niveau : {niveau(config)}" + (f" (au plus {plafonds})" if config.getoption("reel") else " (aucun appel payant possible)")


def pytest_sessionstart(session):
    if session.config.getoption("reel"):
        garde.plafonds = dict(outils.PLAFONDS)
    garde.quand_arret = lambda motif: setattr(session, "shouldstop", motif)
    garde.installer()
    recus = set()

    def arreter(sig, frame):
        # run.py absorbe KeyboardInterrupt (il garde ses résultats et rend la main) : sans l'arrêt
        # ci-dessous, les tests suivants continueraient à dépenser après un Ctrl+C.
        if nettoyage_en_cours or (sig in recus and sig != signal.SIGINT):  # uv peut transmettre un signal deux fois
            return
        recus.add(sig)
        garde.arreter(f"interruption ({signal.Signals(sig).name})")
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, arreter)


def pytest_collection_modifyitems(config, items):
    permis = {"hors réseau": (), "reseau": ("reseau",), "reel": ("reseau", "reel")}[niveau(config)]
    ecartes = [i for i in items if any(i.get_closest_marker(m) and m not in permis for m in ("reseau", "reel"))]
    if ecartes:
        config.hook.pytest_deselected(items=ecartes)
        items[:] = [i for i in items if i not in ecartes]
    # Les tests gratuits d'abord : les payants (à partir du test 10) exigent que les accès aient tous réussi
    items.sort(key=lambda i: i.get_closest_marker("reel") is not None)


# --------------------------------------------------------------------------------------
# Prérequis
# --------------------------------------------------------------------------------------
@pytest.hookimpl(tryfirst=True)  # avant les fixtures, donc avant tout appel
def pytest_runtest_setup(item):
    for marque in item.iter_markers("prerequis"):
        for debut in marque.args:
            for nom, cause in item.config.stash[NON_REMPLIS].items():
                if nom.startswith(debut):
                    pytest.skip(PREFIXE_SAUT + cause)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    rapport = yield
    if rapport.when != "teardown" and not rapport.passed:
        # la cause d'un saut est celle du premier échec de la chaîne
        cause = str(call.excinfo.value).removeprefix(PREFIXE_SAUT) if rapport.skipped else f"{item.originalname} en échec"
        item.config.stash[NON_REMPLIS].setdefault(item.originalname.removeprefix("test_"), cause)
    return rapport


# --------------------------------------------------------------------------------------
# Bilan (test 19)
# --------------------------------------------------------------------------------------
def pytest_terminal_summary(terminalreporter, config):
    ecrire = terminalreporter.write_line
    terminalreporter.section("bilan")
    if garde.arret:
        ecrire(f"Tests arrêtés : {garde.arret}", red=True)
    if config.getoption("reel"):
        if garde._en_vol:
            ecrire(f"attente de {garde._en_vol} appel(s) encore en cours…")
            garde.attendre(float(os.getenv("LLM_LAB_TIMEOUT", "120")) * 2)
        p = garde.plafonds
        ecrire(f"LLM    : {garde.compte['couples']}/{p['couples']} couples, {garde.compte['appels']}/{p['appels']} appels au modèle, {garde.tokens} tokens")
        if garde.sans_decompte:
            ecrire(f"         dont {garde.sans_decompte} appel(s) en erreur, sans décompte de tokens", yellow=True)
        ecrire(f"Serper : {garde.compte['recherches']}/{p['recherches']} recherches, {garde.credits} crédit(s) consommé(s)")
        if garde.compte["recherches"]:
            credit = outils.lire_credit()[1]
            garde.credit_restant = "inconnu" if credit is None else str(credit)
    if garde.credit_restant is not None:
        ecrire(f"Crédit Serper restant : {garde.credit_restant}")
    if niveau(config) != "hors réseau" and (defaut := resolve_provider()) != "serper":
        ecrire(f"ALERTE : sans option, run.py utilise {defaut}, que ces tests ne vérifient pas : ajouter --search-provider serper "
               "au run, ou SEARCH_PROVIDER=serper dans le .env", yellow=True)
    for alerte in garde.alertes:
        ecrire(f"ALERTE : {alerte}", yellow=True)
    n = len(terminalreporter.stats.get("deselected", []))
    if n and not config.getoption("reel"):
        ecrire(f"Niveau « {niveau(config)} » : {n} test(s) non lancé(s). Avant un run : uv run pytest --reel", yellow=True)


# --------------------------------------------------------------------------------------
# Fixtures des tests réseau et des vrais appels
# --------------------------------------------------------------------------------------
@pytest.fixture(scope="session", name="garde")
def _garde():
    return garde


@pytest.fixture(scope="session")
def con():
    """Connexion S3 des tests. Peu de nouvelles tentatives : un S3 en panne doit échouer vite."""
    try:
        c = s3.connect()
    except duckdb.Error as e:
        pytest.fail(f"DuckDB ne peut pas préparer l'accès au S3 (extension httpfs ?)\n{e}", pytrace=False)
    c.execute("SET http_retries = 1; SET http_timeout = 30")
    yield c
    c.close()


@pytest.fixture(scope="session")
def dossier_s3(con):
    """Dossier de ce lancement sur le S3, supprimé à la fin même après un échec ou un Ctrl+C (test 21)."""
    global nettoyage_en_cours
    for vieux in outils.restes(outils.list_files(con, f"{outils.TESTS_DIR}/**"), datetime.now(timezone.utc)):
        if message := outils.supprimer(con, vieux):
            garde.alertes.append(message)
    identifiant = outils.nouvel_id()
    try:
        yield f"{outils.TESTS_DIR}/{identifiant}"
    finally:
        nettoyage_en_cours = True
        try:
            if message := outils.supprimer(con, identifiant):
                garde.alertes.append(message)
        finally:
            nettoyage_en_cours = False


@pytest.fixture(scope="session")
def nomenclature():
    return load_nomenclature()


@pytest.fixture(scope="session")
def exemples():
    return load_examples()


@pytest.fixture(scope="session")
def recherche_serper():
    """Une seule recherche pour les tests 12 et 13."""
    return PROVIDERS["serper"]("MK2 Paris", 5)


@pytest.fixture(scope="session")
def direct(pytestconfig):
    """Le terminal, pour suivre les vrais runs en direct (pytest capture le reste)."""
    with pytestconfig.pluginmanager.getplugin("capturemanager").global_and_fixture_disabled():
        copie = os.fdopen(os.dup(sys.stderr.fileno()), "w", encoding="utf-8")
    yield copie
    copie.close()


@pytest.fixture(scope="session")
def banc(con, dossier_s3, nomenclature, tmp_path_factory, direct):
    """run.py avec de vrais appels, dans le dossier de test du S3."""
    entree = outils.ecrire_jeu(con, f"{dossier_s3}/entrees/magasins_reduits.parquet")
    return outils.Banc(con, entree, f"{dossier_s3}/runs", tmp_path_factory.mktemp("data"), nomenclature, garde, direct=direct)


@pytest.fixture(scope="session")
def run_complet(banc):
    """Le run du test 15, repris par le test 17."""
    return banc.lancer("--limit", str(len(outils.IDS_LLM)), "--workers", "2")
