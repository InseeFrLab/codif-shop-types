"""
outils.py : ce que partagent les tests du pipeline.

    Garde       garde-fou de coût (tests 18 et 19) : compte et plafonne les couples envoyés au LLM, les
                appels au modèle et les recherches Serper, pour toute la session
    JEU         le petit jeu de données des tests 15 à 17
    Banc        où lancer run.py (dossier des runs, entrée, nomenclature) et comment compter les appels ;
                le même code sert aux vrais appels (S3, llm.lab, Serper) et au faux LLM (hors réseau)
    verifier_*  les vérifications des tests 15 à 17

run.py est lancé dans le même processus (run.main()), et non par « uv run run.py » : le garde-fou
ne peut plafonner que ce qui passe par lui.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_hex

import pytest
import requests

import llm.classification
import llm.websearch
import run
from llm import tracage
from common.run_cache import list_files, read_metrics, read_run_info
from common.s3 import S3_DIR
from common.search_providers import PROVIDERS

PLAFONDS = {"couples": 10, "appels": 40, "recherches": 20}  # par lancement, avec --reel
SEUIL_CREDIT = 500  # alerte sous ce crédit Serper restant


# --------------------------------------------------------------------------------------
# Garde-fou de coût
# --------------------------------------------------------------------------------------
class PlafondAtteint(pytest.fail.Exception):
    """Hérite de BaseException (par pytest) : web_search() et classify_with_llm() attrapent Exception
    et continueraient à dépenser."""


class Garde:
    """Compte les appels payants, et les refuse au-delà des plafonds.

    Les trois points de passage sont ceux que le pipeline cherche au moment de l'appel :
    llm.classification.run_agent (un par couple), llm.websearch._create (un par appel au modèle) et
    PROVIDERS["serper"] (un par requête envoyée : une recherche retentée après une panne passagère compte
    autant de fois, voir websearch.ATTENTES_RECHERCHE). Un test qui appelle le modèle ou Serper directement doit
    passer par eux aussi. Le client du modèle peut refaire une fois un appel en échec (max_retries=1, llm/client.py) :
    cette seconde requête n'est pas comptée, et peut partir après un arrêt si l'appel était déjà en cours.
    """

    def __init__(self, plafonds: dict[str, int]):
        self.plafonds = plafonds
        self.compte = dict.fromkeys(PLAFONDS, 0)
        self.tokens = self.credits = self.sans_decompte = 0
        self.arret: str | None = None  # une fois rempli, tout nouvel appel est refusé
        self.quand_arret = lambda motif: None  # ex. arrêter la session pytest
        self.alertes: list[str] = []  # affichées dans le bilan
        self.credit_debut: int | None = None  # lu par le test 12 ; None : inconnu
        self.credit_fin: int | None = None  # relu à la fin, après les recherches
        self.credit_lu = False  # le test 12 a essayé de lire le crédit
        self.test_courant: str | None = None  # dépenses attribuées à ce test (fixé par conftest.py)
        self.detail: dict[str, dict] = {}  # test -> ses dépenses, pour le détail du bilan
        self.resultat_14: str | None = None
        self._verrou = threading.Lock()
        self._en_vol = 0

    def arreter(self, motif: str) -> None:
        self.arret = self.arret or motif
        self.quand_arret(motif)

    def depenses(self, test: str | None) -> dict:
        """Dépenses d'un test (créées au besoin) ; un dictionnaire jetable hors d'un test."""
        vide = dict.fromkeys(PLAFONDS, 0) | {"tokens": 0, "resultats": []}
        return vide if test is None else self.detail.setdefault(test, vide)

    def reserver(self, quoi: str) -> str | None:
        """À appeler AVANT chaque appel payant. Renvoie le test auquel l'appel est attribué."""
        with self._verrou:
            if self.arret:
                raise PlafondAtteint(f"appel refusé, tests arrêtés : {self.arret}", pytrace=False)
            if self.plafonds[quoi] == 0:
                raise PlafondAtteint(f"appel réel refusé ({quoi}) : il faut --reel", pytrace=False)
            if self.compte[quoi] >= self.plafonds[quoi]:
                self.arreter(f"plafond de {self.plafonds[quoi]} {quoi} atteint")
                raise PlafondAtteint(self.arret, pytrace=False)
            self.compte[quoi] += 1
            test = self.test_courant
            self.depenses(test)[quoi] += 1
            return test

    @contextlib.contextmanager
    def _vol(self):
        with self._verrou:
            self._en_vol += 1
        try:
            yield
        finally:
            with self._verrou:
                self._en_vol -= 1

    def couple(self, run_agent):
        def enveloppe(*args, **kwargs):
            self.reserver("couples")
            return run_agent(*args, **kwargs)
        return enveloppe

    def appel(self, create):
        def enveloppe(client, stats, **kwargs):
            test = self.reserver("appels")  # un thread en retard reste attribué à son test
            with self._vol():
                try:
                    reponse = create(client, stats, **kwargs)
                except Exception:
                    self.sans_decompte += 1  # erreur ou délai dépassé : coût inconnu
                    raise
                usage = getattr(reponse, "usage", None)
                with self._verrou:
                    n = getattr(usage, "total_tokens", 0) or 0
                    self.tokens += n
                    self.depenses(test)["tokens"] += n
            return reponse
        return enveloppe

    def recherche(self, search):
        def enveloppe(query, max_results):
            test = self.reserver("recherches")
            with self._verrou:
                self.depenses(test)["resultats"].append(max_results)
            with self._vol():
                trouve = search(query, max_results)
                with self._verrou:
                    self.credits += trouve.get("credits") or 0
            return trouve
        return enveloppe

    def installer(self) -> None:
        """Pour toute la session, sans jamais être retiré : après un plafond, des threads de run.py
        encore en cours appelleraient sinon les vraies fonctions, sans être comptés."""
        llm.classification.run_agent = self.couple(AGENT)
        llm.websearch._create = self.appel(CREATE)
        PROVIDERS["serper"] = self.recherche(SERPER)

    def attendre(self, delai: float) -> None:
        """Laisse finir les appels en cours (leurs tokens comptent dans le bilan)."""
        fin = time.monotonic() + delai
        while self._en_vol and time.monotonic() < fin:
            time.sleep(0.2)


# --------------------------------------------------------------------------------------
# Bilan (test 19)
# --------------------------------------------------------------------------------------
ZERO_ATTENDU = {"test_17_cache"}  # affiché même sans dépense : c'est ce que vérifie le test
LIBELLES = {  # tests qui peuvent dépenser, dans l'ordre du bilan
    "test_10_appel_minimal": "10  réponse minimale du LLM", "test_11_outil_obligatoire": "11  appel d'outil imposé",
    "test_12_recherche": "12  recherche Serper",
    "test_14_enseigne_connue": "14  enseigne connue", "test_15_petit_run_complet": "15  petit run complet",
    "test_16_reprise": "16  reprise d'un run", "test_17_cache": "17  réutilisation (--cache)",
}


def nombre(n) -> str:
    return "inconnu" if n is None else f"{n:,}".replace(",", " ")


def lignes_du_bilan(garde: Garde, reel: bool, niveau: str, non_lances: int, alertes: list[str]) -> list[tuple[str, str | None]]:
    """Lignes du bilan final, chacune avec sa couleur (None, "red" ou "yellow")."""
    lignes = []
    if garde.arret:
        lignes += [(f"Tests arrêtés : {garde.arret}", "red"), ("", None)]
    if reel:
        c, p = garde.compte, garde.plafonds
        lignes += [
            ("Dépenses réelles de ce lancement (les tests s'arrêtent si un plafond est atteint)", None),
            (f"  Magasins envoyés au LLM  {c['couples']:5}   (plafond {p['couples']})", None),
            (f"  Appels au modèle         {c['appels']:5}   (plafond {p['appels']})   {nombre(garde.tokens)} tokens", None),
        ]
        if garde.sans_decompte:
            lignes.append((f"    dont {garde.sans_decompte} appel(s) en erreur, dont les tokens ne sont pas comptés", "yellow"))
        lignes.append((f"  Recherches Serper        {c['recherches']:5}   (plafond {p['recherches']})   "
                       f"{nombre(garde.credits)} crédit(s)", None))
        depense = lambda d: d["couples"] or d["appels"] or d["recherches"]  # noqa: E731
        tests = sorted((t for t, d in garde.detail.items() if depense(d) or t in ZERO_ATTENDU), key=lambda t: (list(LIBELLES).index(t) if t in LIBELLES else len(LIBELLES), t))
        if tests:
            lignes += [("", None), (f"{'Détail par test':31}{'magasins':>9}{'appels':>8}{'tokens':>9}{'recherches':>12}"
                                    "  résultats demandés par recherche", None)]
            for t in tests:
                d = garde.detail[t]
                lignes.append((f"  {LIBELLES.get(t, t)[:29]:29}{d['couples']:9}{d['appels']:8}{nombre(d['tokens']):>9}"
                               f"{d['recherches']:12}  {', '.join(map(str, d['resultats']))}", None))
        if garde.resultat_14:
            lignes += [("", None), (f"Résultat du test 14 : {garde.resultat_14}", None)]
    else:
        lignes.append((f"Aucune dépense : niveau « {niveau} », {non_lances} test(s) payant(s) ou réseau non lancé(s). "
                       "Avant un run : uv run pytest --reel", "yellow"))
    if garde.credit_lu or garde.credit_fin is not None:
        debut = nombre(garde.credit_debut)
        texte = (f"Crédit Serper : {debut} au début, {nombre(garde.credit_fin)} à la fin." if garde.credit_fin is not None
                 else f"Crédit Serper restant : {debut}.")
        lignes += [("", None), (texte, None)]
    lignes.append(("", None))
    if alertes:
        lignes += [("Alertes :", "yellow")] + [(f"  - {a}", "yellow") for a in alertes]
    else:
        lignes.append(("Alertes : aucune.", None))
    return lignes


def lire_credit() -> tuple[int | None, int | None]:
    """(statut HTTP, crédit Serper restant). Gratuit. Adresse non documentée par Serper : None si elle ne
    répond pas comme prévu."""
    try:
        r = requests.get("https://google.serper.dev/account", headers={"X-API-KEY": os.environ["SERPER_API_KEY"]}, timeout=15)
        solde = r.json().get("balance") if r.ok else None
        return r.status_code, solde if isinstance(solde, (int, float)) else None
    except (requests.RequestException, ValueError, AttributeError):
        return None, None


# Fonctions d'origine, avant toute enveloppe
AGENT, CREATE, SERPER = llm.classification.run_agent, llm.websearch._create, PROVIDERS["serper"]


# --------------------------------------------------------------------------------------
# Jeu de données : 4 lignes (colonnes de la vraie liste), 2 codées par la regex et 2 par le LLM
# --------------------------------------------------------------------------------------
JEU = [
    (1, "SUPER U", "ERQUY"),
    (2, "MK2", "PARIS"),
    (3, "ELEPHANT BLEU", "COUDEKERQUE-BRANCHE"),
    (4, "MOBILITES GINKO", "BESANCON"),
]
CODES_REGEX = {1: "112", 3: "641"}  # ID -> code posé par les règles
IDS_LLM = [i for i, *_ in JEU if i not in CODES_REGEX]
ENSEIGNE_TEST, COMMUNE_TEST, CODE_ATTENDU = "MOBILITES GINKO", "BESANCON", "651"  # test 14


def ecrire_jeu(con, chemin: str, jeu: list[tuple] = JEU) -> str:
    con.execute("CREATE OR REPLACE TEMP TABLE _jeu (ID INTEGER, MAG_DEP VARCHAR, COM_DEP VARCHAR)")
    con.executemany("INSERT INTO _jeu VALUES (?, ?, ?)", jeu)
    con.execute(f"COPY (SELECT * FROM _jeu ORDER BY ID) TO '{chemin}' (FORMAT parquet)")
    return chemin


# --------------------------------------------------------------------------------------
# Lancer run.py
# --------------------------------------------------------------------------------------
class _Duplicata(io.StringIO):
    """Garde le journal de run.py, et l'affiche en direct si on le demande."""

    def __init__(self, direct):
        super().__init__()
        self.direct = direct

    def write(self, texte: str) -> int:
        if self.direct:
            self.direct.write(texte)
            self.direct.flush()
        return super().write(texte)


@contextlib.contextmanager
def sortie_en_echec():
    """Le pipeline signale ses erreurs d'entrée par SystemExit : en faire un échec lisible."""
    try:
        yield
    except SystemExit as e:
        pytest.fail(f"arrêt du pipeline : {e}", pytrace=False)


@dataclass
class Run:
    """Un lancement de run.py."""
    code: int
    journal: str
    run_id: str
    dossier: str
    sortie: str
    lignes: list[dict]

    def par_id(self) -> dict[int, dict]:
        return {ligne["ID"]: ligne for ligne in self.lignes}


@dataclass
class Banc:
    con: object
    entree: str
    runs_dir: str
    data_dir: Path  # remplace data/ (cache local des runs)
    nomenclature: dict[str, str]
    garde: Garde
    options: list[str] = field(default_factory=list)  # options de création de run propres à ce banc
    direct: object = None  # flux où afficher le journal en direct

    def lancer(self, *args: str, resume: str | None = None) -> Run:
        """run.main() avec ces options ; nouveau run, ou reprise du run `resume`."""
        base = ["--resume", resume] if resume else [self.entree, "--search-provider", "serper", *self.options]
        journal = _Duplicata(self.direct)
        with pytest.MonkeyPatch.context() as mp, contextlib.redirect_stderr(journal), sortie_en_echec():
            mp.setattr(sys, "argv", ["run.py", *base, "--runs-dir", self.runs_dir, *args])
            mp.setattr(run, "DATA_DIR", self.data_dir)
            code = run.main()
        texte = journal.getvalue()
        trouve = re.search(r"^Run (run_\S+) :", texte, re.M)
        run_id = resume or (trouve and trouve[1])
        assert run_id, f"run.py n'a pas créé de run (code retour {code}) :\n{texte}"
        dossier = f"{self.runs_dir}/{run_id}"
        sortie = f"{dossier}/{Path(self.entree).stem}_coded.parquet"
        return Run(code, texte, run_id, dossier, sortie, lire(self.con, sortie))

    def cache_local(self, r: Run) -> Path:
        return self.data_dir / "cache" / f"{r.run_id}.jsonl"


def lire(con, chemin: str) -> list[dict]:
    """Lignes d'un Parquet, dans l'ordre du fichier."""
    cur = con.execute("SELECT * EXCLUDE (file_row_number) FROM read_parquet(?, file_row_number = true) ORDER BY file_row_number", [chemin])
    noms = [d[0] for d in cur.description]
    return [dict(zip(noms, ligne)) for ligne in cur.fetchall()]


# --------------------------------------------------------------------------------------
# Vérifications
# --------------------------------------------------------------------------------------
def verifier_recherches(recherches: list[dict]) -> None:
    """Au moins une recherche web a RÉUSSI, avec des résultats. Depuis que le pipeline abandonne un couple
    dont une recherche échoue, une ligne codée n'a plus de recherche en échec (champ "erreur") ; mais une
    recherche peut réussir sans résultat, ou être refusée (requête vide) : compter les recherches ne suffit pas."""
    assert recherches, "aucune recherche web"
    reussies = [r for r in recherches if not r.get("erreur") and r["resultats"]]
    assert reussies, "aucune recherche web réussie : " + " ; ".join(
        f"{r.get('requete')!r} -> {r.get('erreur') or 'aucun résultat'}" for r in recherches)
    for r in reussies:
        assert r["requete"], f"recherche sans requête : {r}"
        for resultat in r["resultats"]:
            assert {"titre", "url", "extrait"} <= resultat.keys(), f"résultat incomplet : {resultat}"


def verifier_sortie(r: Run, nomenclature: dict[str, str]) -> None:
    """La sortie a les lignes de l'entrée, dans le même ordre, et chaque ligne est cohérente."""
    assert [(x["ID"], x["MAG_DEP"], x["COM_DEP"]) for x in r.lignes] == JEU, "lignes ou ordre différents de l'entrée"
    ratees = [f"{x['MAG_DEP']} : {x['method']} {x['error'] or ''}" for x in r.lignes if x["method"] not in ("regex", "llm")]
    assert not ratees, "lignes non codées : " + " ; ".join(ratees)
    for x in r.lignes:
        nom = x["MAG_DEP"]
        assert x["code"] in nomenclature, f"{nom} : code {x['code']!r} absent de la nomenclature"
        assert x["store_type"] == nomenclature[x["code"]], f"{nom} : libellé {x['store_type']!r} faux pour le code {x['code']}"
        assert x["error"] is None
        if x["ID"] in CODES_REGEX:
            assert (x["method"], x["code"]) == ("regex", CODES_REGEX[x["ID"]]), f"{nom} : {x['method']} {x['code']}"
            remplies = [c for c, v in x.items() if (c.startswith("llm_") or c == "trace_json") and v is not None]
            assert not remplies, f"{nom} : ligne regex avec des colonnes du LLM remplies : {remplies}"
        else:
            assert x["method"] == "llm", f"{nom} : méthode {x['method']}"
            assert x["llm_websearch"] is True and x["llm_search_provider"] == "serper"
            trace = json.loads(x["trace_json"])
            assert len(trace) == x["llm_search_count"], f"{nom} : trace incomplète"
            verifier_recherches(trace)
            for colonne in ("llm_tokens", "llm_calls", "llm_duration_s", "llm_inference_s"):
                assert x[colonne] and x[colonne] > 0, f"{nom} : {colonne} = {x[colonne]}"


def verifier_fin(banc: Banc, r: Run) -> None:
    """Le run est marqué terminé et son cache a disparu (S3 et local). Le code retour et le journal de
    run.py ne suffisent pas : un échec de suppression n'est qu'un avertissement."""
    assert r.code == 0
    assert "ATTENTION" not in r.journal, r.journal
    assert read_run_info(banc.con, r.dossier)["complete"] is True
    assert list_files(banc.con, f"{r.dossier}/cache/*.parquet") == [], "le cache du run n'a pas été supprimé"
    assert not banc.cache_local(r).exists(), "le cache local du run n'a pas été supprimé"


def verifier_run_complet(banc: Banc, r: Run) -> None:
    """Test 15."""
    verifier_sortie(r, banc.nomenclature)
    verifier_fin(banc, r)
    # Version du prompt fixée dans run.json, sur chaque ligne du LLM ; lien vers sa trace si Langfuse trace
    version = read_run_info(banc.con, r.dossier)["prompt"]["version"]
    for x in (x for x in r.lignes if x["ID"] in IDS_LLM):
        assert x["llm_prompt_version"] == version, f"{x['MAG_DEP']} : version du prompt {x['llm_prompt_version']} au lieu de {version}"
        assert (x["llm_trace_url"] is not None) == tracage.actif(), f"{x['MAG_DEP']} : lien de trace {x['llm_trace_url']!r}"
    mesures = read_metrics(banc.con, r.dossier)
    assert mesures, "metrics.json absent"
    assert (mesures["sessions"], mesures["couples_called"], mesures["couples_error"]) == (1, len(IDS_LLM), 0), mesures


def verifier_reprise(banc: Banc) -> None:
    """Test 16 : un run limité à un appel, puis repris, ne refait pas l'appel déjà fait."""
    debut = banc.lancer("--limit", "1", "--workers", "1")
    methodes = [(x["method"], x["error"]) for x in debut.lignes if x["ID"] in IDS_LLM]
    assert methodes == [("llm", None), ("pending", None)], f"après --limit 1 : {methodes}"
    assert read_run_info(banc.con, debut.dossier)["complete"] is False
    assert len(list_files(banc.con, f"{debut.dossier}/cache/*.parquet")) == 1, "pas de checkpoint dans le dossier du run"
    # Sans le cache local, comme depuis un autre service : seule la copie du dossier du run peut servir
    banc.cache_local(debut).unlink()

    avant = banc.garde.compte["couples"]
    fin = banc.lancer("--limit", "1", resume=debut.run_id)
    assert banc.garde.compte["couples"] - avant == 1, "la reprise n'a pas fait exactement l'appel restant"
    verifier_sortie(fin, banc.nomenclature)
    verifier_fin(banc, fin)
    assert fin.par_id()[IDS_LLM[0]] == debut.par_id()[IDS_LLM[0]], "la réponse déjà obtenue a changé"
    mesures = read_metrics(banc.con, fin.dossier)
    assert (mesures["sessions"], mesures["couples_called"], mesures["couples_error"]) == (2, 2, 0), mesures


def verifier_cache(banc: Banc, source: Run) -> None:
    """Test 17 : --cache reprend les réponses du LLM d'un run précédent, sans aucun appel."""
    avant = dict(banc.garde.compte)
    # --limit 0 : si --cache ne marche plus, les lignes restent en attente au lieu de coûter des appels
    r = banc.lancer("--limit", "0", "--cache", source.run_id)
    assert banc.garde.compte == avant, "des appels ont été faits malgré --cache"
    verifier_sortie(r, banc.nomenclature)
    verifier_fin(banc, r)
    for x in r.lignes:
        attendu = dict(source.par_id()[x["ID"]])
        if x["ID"] in IDS_LLM:
            attendu["cache_source"] = source.sortie
        assert x == attendu, f"{x['MAG_DEP']} : différent du run repris"
    assert read_metrics(banc.con, r.dossier) is None, "metrics.json n'est écrit que si le LLM est appelé"


# --------------------------------------------------------------------------------------
# Dossier de test sur le S3 : <S3>/tests/<identifiant du lancement>/
# --------------------------------------------------------------------------------------
TESTS_DIR = f"{S3_DIR}/tests"
ID_LANCEMENT = re.compile(r"tests_(\d{8}T\d{6})Z_[0-9a-f]{8}")
AGE_MAX = timedelta(hours=24)


def nouvel_id() -> str:
    return f"tests_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}Z_{token_hex(4)}"


def restes(fichiers: list[str], maintenant: datetime) -> list[str]:
    """Identifiants des lancements de plus de 24 h dont il reste des fichiers (lancement tué, jeton expiré)."""
    ids = {f.removeprefix(f"{TESTS_DIR}/").split("/")[0] for f in fichiers if f.startswith(f"{TESTS_DIR}/")}
    vieux = []
    for i in sorted(ids):
        m = ID_LANCEMENT.fullmatch(i)
        if m and maintenant - datetime.strptime(m[1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc) > AGE_MAX:
            vieux.append(i)
    return vieux


def supprimer(con, identifiant: str) -> str | None:
    """Supprime le dossier d'un lancement. Renvoie un message si des fichiers restent, sans lever d'exception."""
    if not ID_LANCEMENT.fullmatch(identifiant):  # garde-fou avant une suppression récursive
        raise ValueError(f"identifiant de lancement inattendu : {identifiant!r}")
    dossier = f"{TESTS_DIR}/{identifiant}/"
    commande = ["aws", "s3", "rm", dossier, "--recursive"]
    if os.getenv("AWS_ENDPOINT_URL"):
        commande += ["--endpoint-url", os.environ["AWS_ENDPOINT_URL"]]
    try:
        # autre session : un Ctrl+C dans le terminal n'interrompt pas la suppression
        fait = subprocess.run(commande, capture_output=True, text=True, timeout=120, start_new_session=True)
        detail = fait.stderr.strip()
        if not list_files(con, f"{dossier}**"):
            return None
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
    return f"dossier de test non supprimé ({detail}). À la main : aws s3 rm {dossier} --recursive"


def expliquer_s3(e: Exception) -> str:
    """Cause probable d'une erreur S3 (le S3 du SSP Cloud ne dit pas « expiré » pour un jeton expiré)."""
    texte = str(e)
    if any(c in texte for c in ("InvalidAccessKeyId", "InvalidTokenId", "ExpiredToken")):
        cause = "jeton S3 expiré ou invalide : renouveler les variables AWS_* ou ouvrir un nouveau service"
    elif "SignatureDoesNotMatch" in texte:
        cause = "AWS_SECRET_ACCESS_KEY ne correspond pas à AWS_ACCESS_KEY_ID"
    elif "403" in texte or "AccessDenied" in texte:
        cause = "accès refusé (403) : identifiants expirés, ou sans droits sur le bucket du projet"
    else:
        cause = "S3 injoignable ou en erreur"
    if not os.getenv("AWS_SESSION_TOKEN"):
        cause += ("\n(AWS_SESSION_TOKEN est vide : normal avec un compte de service, mais pas avec les identifiants "
                  "temporaires d'un service du SSP Cloud)")
    return f"{cause}\n{type(e).__name__}: {texte[:500]}"
