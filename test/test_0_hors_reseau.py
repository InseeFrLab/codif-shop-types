"""
Tests gratuits, sans réseau : les tests 15 à 17 rejoués avec un faux LLM, et le garde-fou de coût.

Seuls le client du modèle et Serper sont remplacés : règles, prompt, boucle d'outils, lecture de la
réponse, cache, reprise et écriture de la sortie sont ceux du pipeline.
"""

import base64
import io
import json
import re
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace as Objet

import duckdb
import pytest

import common.s3
import llm.classification
import llm.prompt
import llm.websearch
import outils
from llm import tracage
import run
from common.run_cache import read_metrics, read_run_info
from common.search_providers import PROVIDERS
from outils import CODES_REGEX, IDS_LLM, JEU, Banc, Garde, PlafondAtteint
from rules import REGLES, coder

CODES_FAUX_LLM = {"MK2": "621", "MOBILITES GINKO": "651", "ABRITEL": "519"}


class FauxModele:
    """Client OpenAI minimal : demande une recherche si l'outil est imposé, sinon répond en JSON."""

    def __init__(self):
        self.chat = Objet(completions=self)

    def create(self, *, messages, tool_choice=None, **_):
        time.sleep(0.02)  # les durées du pipeline sont arrondies à 0,01 s
        nom = re.search(r"^- Nom : (.*)$", messages[0]["content"], re.M)[1]
        contenu, appels = None, None
        if tool_choice == "required":
            appels = [Objet(id="1", function=Objet(name="web_search", arguments=json.dumps({"query": nom})))]
        else:
            contenu = json.dumps({"code": CODES_FAUX_LLM[nom], "confiance": "haute", "justification": f"faux LLM : {nom}"})
        return Objet(choices=[Objet(message=Objet(content=contenu, tool_calls=appels))],
                     usage=Objet(total_tokens=12, prompt_tokens=10, completion_tokens=2))


def fausse_recherche(query, max_results):
    time.sleep(0.02)
    return {"resultats": [{"titre": query, "url": "https://exemple.fr", "extrait": "extrait", "moteurs": ["google"]}],
            "moteurs_utilises": ["google"], "moteurs_en_echec": [], "credits": 1}


@pytest.fixture(autouse=True)
def sans_langfuse(monkeypatch):
    """Aucun test de ce fichier ne contacte Langfuse, même si le .env le configure : ni prompt, ni traces."""
    for nom in (*tracage.VARIABLES, "LANGFUSE_HOST"):
        monkeypatch.delenv(nom, raising=False)
    for nom, valeur in (("_client", None), ("_coupe", False), ("_projet", None)):
        monkeypatch.setattr(tracage, nom, valeur)


@pytest.fixture
def banc(tmp_path, monkeypatch):
    """run.py en local, avec le faux LLM et un garde-fou à part (celui de la session n'est pas touché)."""
    def interdit(*_, **__):
        pytest.fail("accès au S3 dans un test hors réseau")

    for nom in ("LLM_LAB_API_KEY", "LLM_LAB_MODEL", "SERPER_API_KEY"):  # exigées par run.py avant la passe LLM
        monkeypatch.setenv(nom, "faux")
    monkeypatch.setattr(run, "connect", interdit)
    monkeypatch.setattr(common.s3, "connect", interdit)
    garde = Garde(dict(outils.PLAFONDS))
    monkeypatch.setattr(llm.websearch, "get_client", FauxModele)
    monkeypatch.setattr(llm.classification, "run_agent", garde.couple(outils.AGENT))
    monkeypatch.setattr(llm.websearch, "_create", garde.appel(outils.CREATE))
    monkeypatch.setitem(PROVIDERS, "serper", garde.recherche(fausse_recherche))

    codes = sorted({r.code[:i] for r in REGLES for i in range(1, len(r.code) + 1)})
    nomenclature = {c: f"Libellé {c}" for c in codes}
    chemin = tmp_path / "nomenclature.csv"
    chemin.write_text("code;libellé\n" + "".join(f"{c};{lib}\n" for c, lib in nomenclature.items()), encoding="utf-8")
    con = duckdb.connect()
    entree = outils.ecrire_jeu(con, str(tmp_path / "magasins_reduits.parquet"))
    avant = set(threading.enumerate())
    yield Banc(con, entree, str(tmp_path / "runs"), tmp_path / "data", nomenclature, garde,
               ["--nomenclature", str(chemin), "--prompt-source", "fichier"])
    # Après un plafond, run.py rend la main sans attendre ses threads. Il faut les attendre ici, avant que
    # monkeypatch ne remette les vraies fonctions : avec --reel, un thread en retard ferait un vrai appel.
    for thread in set(threading.enumerate()) - avant:
        thread.join(10)
        assert not thread.is_alive(), "un thread de run.py survit au test"


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------
def test_jeu_de_donnees():
    """2 lignes codées par la regex, 2 envoyées au LLM : à revoir si une nouvelle règle les code."""
    codes = {i: r["code"] for i, nom, _ in JEU if (r := coder(nom))["statut"] == "code"}
    assert codes == CODES_REGEX


def test_run_complet(banc):
    r = banc.lancer("--limit", "2")
    outils.verifier_run_complet(banc, r)
    assert banc.garde.compte == {"couples": 2, "appels": 4, "recherches": 2}
    for x in (r.par_id()[i] for i in IDS_LLM):  # chaque réponse est sur la ligne de son magasin
        nom = x["MAG_DEP"]
        assert (x["code"], x["llm_confidence"], x["llm_justification"]) == (CODES_FAUX_LLM[nom], "haute", f"faux LLM : {nom}")
        assert json.loads(x["trace_json"])[0]["requete"] == nom


def test_reprise(banc):
    outils.verifier_reprise(banc)


def test_cache(banc):
    outils.verifier_cache(banc, banc.lancer())


def test_cache_origine_et_commune(banc, tmp_path):
    """Une réponse reprise deux fois garde son fichier d'origine ; elle ne vaut que pour sa commune."""
    source = banc.lancer()
    avant = dict(banc.garde.compte)
    relais = banc.lancer("--limit", "0", "--cache", source.run_id)
    r = banc.lancer("--limit", "0", "--cache", relais.run_id)
    assert {x["cache_source"] for x in r.lignes if x["ID"] in IDS_LLM} == {source.sortie}
    banc.entree = outils.ecrire_jeu(banc.con, str(tmp_path / "lyon.parquet"), [(1, "MK2", "LYON")])
    assert [x["method"] for x in banc.lancer("--limit", "0", "--cache", source.run_id).lignes] == ["pending"]
    assert banc.garde.compte == avant


def test_cache_puis_reprise(banc):
    """Pipeline Argo avec un cache partiel : la reprise ne renvoie pas au LLM les lignes venues du cache."""
    source = banc.lancer("--limit", "1")
    debut = banc.lancer("--no-llm", "--cache", source.run_id)
    avant = banc.garde.compte["couples"]
    fin = banc.lancer(resume=debut.run_id)
    assert banc.garde.compte["couples"] - avant == 1
    outils.verifier_sortie(fin, banc.nomenclature)
    outils.verifier_fin(banc, fin)
    assert [x["cache_source"] for x in fin.lignes] == [None, source.sortie, None, None]


def test_run_termine(banc):
    """Reprendre un run terminé ne refait aucun appel (nouvelle tentative d'Argo)."""
    r = banc.lancer()
    avant = dict(banc.garde.compte)
    assert banc.lancer("--fail-if-incomplete", resume=r.run_id).code == 0
    assert banc.garde.compte == avant


def test_ligne_en_erreur(banc, tmp_path, monkeypatch):
    """Une réponse invalide met la ligne en erreur, jamais dans le cache du run : la reprise ne refait qu'elle."""
    with monkeypatch.context() as mp:
        mp.setitem(CODES_FAUX_LLM, "MK2", "000")
        debut = banc.lancer("--fail-if-incomplete", "--summary-dir", str(tmp_path / "bilan"))
    assert debut.code == 3  # code retour qui déclenche la nouvelle tentative d'Argo
    ligne = debut.par_id()[2]
    assert (ligne["method"], ligne["code"]) == ("error", None) and ligne["error"]
    assert (tmp_path / "bilan" / "n_llm").read_text() == "1"

    avant = banc.garde.compte["couples"]
    fin = banc.lancer("--fail-if-incomplete", resume=debut.run_id)
    assert banc.garde.compte["couples"] - avant == 1
    outils.verifier_sortie(fin, banc.nomenclature)
    outils.verifier_fin(banc, fin)


class ModeleInsatiable(FauxModele):
    """Demande deux recherches à chaque tour, tant que les outils ne sont pas interdits."""
    demandes: list = []  # num_results demandés, dans l'ordre (None : argument absent)
    prompts: list = []
    outils_vus: list = []

    def create(self, *, messages, tools=None, tool_choice=None, **_):
        self.prompts.append(messages[0]["content"])
        self.outils_vus.append(tools)
        if tool_choice == "none":
            # une réponse par demande d'outil, sinon le vrai serveur refuse la conversation
            attendues = [a.id for m in messages if not isinstance(m, dict) for a in m.tool_calls]
            assert [m["tool_call_id"] for m in messages if isinstance(m, dict) and m["role"] == "tool"] == attendues
            return super().create(messages=messages, tool_choice=tool_choice)
        appels = []
        for i in range(2):
            n = self.demandes.pop(0) if self.demandes else None
            args = {"query": f"requête {i}"} | ({} if n is None else {"num_results": n})
            appels.append(Objet(id=f"{len(messages)}-{i}", function=Objet(name="web_search", arguments=json.dumps(args))))
        return Objet(choices=[Objet(message=Objet(content=None, tool_calls=appels))],
                     usage=Objet(total_tokens=12, prompt_tokens=10, completion_tokens=2))


@pytest.fixture
def insatiable(banc, monkeypatch):
    for nom in ("demandes", "prompts", "outils_vus"):
        monkeypatch.setattr(ModeleInsatiable, nom, [])
    monkeypatch.setattr(llm.websearch, "get_client", ModeleInsatiable)
    return ModeleInsatiable


def test_maximum_de_recherches(banc, insatiable):
    """Le maximum du run est dans le prompt, dans run.json et bloqué par le code, même après une reprise."""
    debut = banc.lancer("--no-llm", "--max-searches", "3", "--max-results", "12")
    info = read_run_info(banc.con, debut.dossier)
    assert (info["max_searches"], info["max_results"]) == (3, 12)
    fin = banc.lancer(resume=debut.run_id)
    outils.verifier_sortie(fin, banc.nomenclature)
    assert [x["llm_search_count"] for x in fin.lignes if x["ID"] in IDS_LLM] == [3, 3]
    assert banc.garde.compte == {"couples": 2, "appels": 6, "recherches": 6}  # 2 tours de recherche, puis la réponse
    assert all("recherches : 3)" in p and "jusqu'à 12," in p and "renvoie 5 résultats" in p for p in insatiable.prompts)
    assert {t[0]["function"]["parameters"]["properties"]["num_results"]["maximum"] for t in insatiable.outils_vus} == {12}


def test_nombre_de_resultats(banc, insatiable, monkeypatch):
    """Le modèle choisit le nombre de résultats de chaque recherche, dans la limite du run."""
    recus = []
    def recherche(query, max_results):
        recus.append(max_results)
        return fausse_recherche(query, max_results)
    monkeypatch.setitem(PROVIDERS, "serper", banc.garde.recherche(recherche))
    insatiable.demandes[:] = [15, 50, None, "dix", 0, "8"]
    r = banc.lancer("--limit", "1", "--max-searches", "6")  # --max-results : 10 par défaut
    assert recus == [10, 10, 5, 5, 5, 8]
    assert [s["nb_demandes"] for s in json.loads(r.par_id()[IDS_LLM[0]]["trace_json"])] == recus
    recus.clear()
    banc.lancer("--limit", "1", "--max-searches", "1", "--max-results", "2")  # maximum sous la valeur par défaut
    assert recus == [2]


@pytest.mark.parametrize("option", ["--max-searches", "--max-results"])
@pytest.mark.parametrize("valeur", ["0", "-1", "trois", ""])
def test_maximum_invalide(banc, option, valeur):
    with pytest.raises(pytest.fail.Exception, match="arrêt du pipeline : 2"):
        banc.lancer(option, valeur)


def test_ecriture_refusee(banc, monkeypatch):
    """Dossier du run en lecture seule : la reprise échoue avant tout appel, au lieu de payer pour rien."""
    debut = banc.lancer("--no-llm")

    def refus(*_):
        raise duckdb.IOException("403 AccessDenied")
    monkeypatch.setattr(run, "write_run_info", refus)
    with pytest.raises(duckdb.IOException):
        banc.lancer(resume=debut.run_id)
    assert banc.garde.compte["couples"] == 0


def test_deux_temps(banc, tmp_path):
    """Pipeline Argo : cache et regex d'abord, LLM ensuite, donnent la même sortie qu'un run en une fois."""
    def bilan(r, *args):
        dossier = tmp_path / f"bilan_{r}"
        return dossier, ["--summary-dir", str(dossier), *args]

    dossier, options = bilan(1, "--no-llm", "--fail-if-incomplete")
    debut = banc.lancer(*options)
    assert debut.code == run.EXIT_INCOMPLETE
    assert {f.name: f.read_text() for f in dossier.iterdir()} == {
        "run_id": debut.run_id, "n_cache": "0", "n_regex": "2", "n_llm": "2"}
    assert banc.garde.compte["couples"] == 0 and read_metrics(banc.con, debut.dossier) is None

    fin = banc.lancer("--fail-if-incomplete", resume=debut.run_id)
    outils.verifier_run_complet(banc, fin)

    variables = ("llm_duration_s", "llm_inference_s", "llm_search_s", "trace_json")  # durées mesurées
    def stable(r):
        return [{c: v for c, v in x.items() if c not in variables} for x in r.lignes]
    assert stable(fin) == stable(banc.lancer())

    dossier, options = bilan(2, "--no-llm", "--fail-if-incomplete", "--cache", fin.run_id)
    assert banc.lancer(*options).code == 0  # tout vient du cache ou des regex : rien à envoyer au LLM
    assert {n: (dossier / n).read_text() for n in ("n_cache", "n_regex", "n_llm")} == {"n_cache": "2", "n_regex": "2", "n_llm": "0"}


def test_commune_vide_et_doublon(banc, tmp_path):
    """La commune vide fait partie de la clé (jamais NULL) ; un couple en double n'est classé qu'une fois."""
    jeu = [(1, "ABRITEL", None), (2, "MK2", "PARIS"), (3, "ABRITEL", None), (4, "MK2", "PARIS")]
    banc.entree = outils.ecrire_jeu(banc.con, str(tmp_path / "doublon.parquet"), jeu)
    debut = banc.lancer("--limit", "1")
    banc.cache_local(debut).unlink()
    fin = banc.lancer(resume=debut.run_id)
    assert banc.garde.compte["couples"] == 2
    assert [(x["COM_DEP"], x["code"]) for x in fin.lignes] == [(None, "519"), ("PARIS", "621")] * 2
    repris = banc.lancer("--limit", "0", "--cache", fin.run_id)
    assert [x["cache_source"] for x in repris.lignes] == [fin.sortie] * 4


def test_run_incomplet(banc):
    """Le code retour d'un run incomplet ne change pas sans l'option."""
    assert banc.lancer("--no-llm").code == 0


def test_recherche_en_echec(banc, monkeypatch):
    """Serper en panne : run.py finit normalement, mais les vérifications doivent le voir."""
    def panne(query, max_results):
        raise RuntimeError("403 crédit épuisé")
    monkeypatch.setitem(PROVIDERS, "serper", banc.garde.recherche(panne))
    r = banc.lancer()
    assert r.code == 0 and all(x["llm_websearch"] for x in r.lignes if x["ID"] in IDS_LLM)
    with pytest.raises(AssertionError, match="aucune recherche web réussie.*403 crédit épuisé"):
        outils.verifier_sortie(r, banc.nomenclature)


# --------------------------------------------------------------------------------------
# Prompt versionné et traces Langfuse (vrai SDK, spans gardés en mémoire : rien ne part)
# --------------------------------------------------------------------------------------
class FauxPromptLangfuse:
    """Ce que renvoie get_prompt du SDK : ici, la copie locale sous un numéro de version."""
    def __init__(self, version: int, texte: str | None = None):
        local = llm.prompt.lire_fichier()
        self.name, self.version = llm.prompt.NOM, version
        self.prompt = local.texte if texte is None else texte
        self.config = {"consignes_recherche": local.consignes}


@pytest.fixture
def langfuse_memoire(monkeypatch):
    """Le vrai client Langfuse, dont les spans restent en mémoire (adresse locale fermée : rien ne sort) ;
    get_prompt renvoie la copie locale en version 7. Renvoie l'exportateur, et la liste des get_prompt reçus.
    À demander avant banc : les threads du SDK existent alors avant que banc ne relève les siens."""
    from langfuse import Langfuse
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    cle = f"pk-lf-test-{time.monotonic_ns()}"  # le SDK garde un client par clé publique
    for nom, valeur in (("LANGFUSE_PUBLIC_KEY", cle), ("LANGFUSE_SECRET_KEY", "sk-lf-test"),
                        ("LANGFUSE_BASE_URL", "http://127.0.0.1:9")):
        monkeypatch.setenv(nom, valeur)
    exportateur = InMemorySpanExporter()
    client = Langfuse(public_key=cle, secret_key="sk-lf-test", base_url="http://127.0.0.1:9", span_exporter=exportateur)
    demandes = []

    def get_prompt(nom, *, version=None, label=None, **_):
        demandes.append((nom, version, label))
        return FauxPromptLangfuse(version or 7)
    monkeypatch.setattr(client, "get_prompt", get_prompt)
    monkeypatch.setattr(tracage, "_client", client)
    monkeypatch.setattr(tracage, "_projet", "projet-test")
    monkeypatch.setattr(tracage, "demarrer", lambda: "traces Langfuse : en mémoire (test)")
    yield exportateur, demandes
    client.shutdown()


def spans_par_trace(exportateur) -> dict[int, list]:
    traces: dict[int, list] = {}
    for span in exportateur.get_finished_spans():
        traces.setdefault(span.context.trace_id, []).append(span)
    return traces


def test_prompt_remplir():
    assert llm.prompt.remplir("a {{x}} b {{ y }}", x="{{y}}", y=2) == "a {{y}} b 2"  # une seule passe
    with pytest.raises(ValueError, match="sans valeur : y"):
        llm.prompt.remplir("{{x}} {{y}}", x=1)


def test_prompt_verifier():
    local = llm.prompt.lire_fichier()
    config = {"consignes_recherche": local.consignes}
    assert llm.prompt.verifier(local.texte, config) == local.consignes
    with pytest.raises(ValueError, match="nomenclature"):
        llm.prompt.verifier(local.texte.replace("{{nomenclature}}", ""), config)
    with pytest.raises(ValueError, match="consignes_recherche"):
        llm.prompt.verifier(local.texte, {"consignes_recherche": {"obligatoire": "x"}})


def test_prompt_langfuse_injoignable(monkeypatch):
    """Sans clés, ou Langfuse en panne : arrêt avant tout appel, avec la solution de secours."""
    with pytest.raises(SystemExit, match="LANGFUSE_PUBLIC_KEY.*--prompt-source fichier"):
        llm.prompt.charger("langfuse")
    for nom in tracage.VARIABLES:
        monkeypatch.setenv(nom, "x")

    class EnPanne:
        def get_prompt(self, *_, **__):
            raise ConnectionError("refusée")
    monkeypatch.setattr(tracage, "_client", EnPanne())
    with pytest.raises(SystemExit, match="injoignable.*ConnectionError.*--prompt-source fichier"):
        llm.prompt.charger("langfuse")


def faux_projets(monkeypatch, projets):
    """Remplace l'appel HTTP de tracage.projet ; renvoie la liste des requêtes reçues."""
    requetes = []

    class Reponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def urlopen(requete, timeout):
        requetes.append(requete)
        return Reponse(json.dumps({"data": projets, "meta": {}}).encode())
    monkeypatch.setattr(tracage.urllib.request, "urlopen", urlopen)
    return requetes


def test_langfuse_projet_sans_organisation(monkeypatch):
    """Le serveur du SSP Cloud ne renvoie pas « organization » (que le modèle du SDK exige) : lu quand même."""
    for nom, valeur in zip(tracage.VARIABLES, ("pk-lf-x", "sk-lf-y", "http://127.0.0.1:9/")):
        monkeypatch.setenv(nom, valeur)
    requetes = faux_projets(monkeypatch, [{"id": "p1", "name": "codif_shops", "metadata": {}}])
    assert "traces Langfuse : http://127.0.0.1:9 " in tracage.demarrer()
    assert tracage.trace_url("t1") == "http://127.0.0.1:9/project/p1/traces/t1"
    (requete,) = requetes
    assert requete.full_url == "http://127.0.0.1:9/api/public/projects"
    assert requete.get_header("Authorization") == "Basic " + base64.b64encode(b"pk-lf-x:sk-lf-y").decode()
    faux_projets(monkeypatch, [])
    monkeypatch.setattr(tracage, "_projet", None)
    assert tracage.demarrer().startswith("ATTENTION : Langfuse ne répond pas (LookupError")
    assert tracage.trace_url("t1") is None and not tracage.actif()


def test_prompt_publier(monkeypatch, capsys):
    """publier : premier envoi, refus d'une copie identique ; le message nomme le projet des clés."""
    for nom in tracage.VARIABLES:
        monkeypatch.setenv(nom, "http://127.0.0.1:9")
    faux_projets(monkeypatch, [{"id": "p1", "name": "codif_shops", "metadata": {}}])
    local = llm.prompt.lire_fichier()
    creees = []

    class Faux:
        class api:
            class prompts:
                @staticmethod
                def get(nom, label):
                    if not creees:
                        raise LookupError("introuvable")
                    return Objet(prompt=creees[-1]["prompt"], config=creees[-1]["config"], version=len(creees))

        def create_prompt(self, **kwargs):
            creees.append(kwargs)
            return Objet(version=len(creees))
    monkeypatch.setattr(tracage, "_client", Faux())
    llm.prompt.publier("production", "version initiale")
    assert creees == [{"name": "classification", "prompt": local.texte, "type": "text", "labels": ["production"],
                       "config": {"consignes_recherche": local.consignes}, "commit_message": "version initiale"}]
    sortie = capsys.readouterr().out
    assert "version 1 créée, étiquette production" in sortie
    assert "projet « codif_shops » : http://127.0.0.1:9/project/p1/prompts/classification" in sortie
    with pytest.raises(SystemExit, match="identique à la version 1 du projet « codif_shops »"):
        llm.prompt.publier("production", None)
    assert len(creees) == 1


def test_prompt_fige_dans_le_run(langfuse_memoire, banc):
    """La version du prompt est fixée à la création du run ; la reprise recharge la même, par son numéro."""
    _, demandes = langfuse_memoire
    debut = banc.lancer("--no-llm", "--prompt-source", "langfuse")
    info = read_run_info(banc.con, debut.dossier)["prompt"]
    assert {k: info[k] for k in ("source", "nom", "version", "etiquette")} == {
        "source": "langfuse", "nom": "classification", "version": 7, "etiquette": "production"}
    assert info["sha256"] == llm.prompt.lire_fichier().empreinte
    fin = banc.lancer(resume=debut.run_id)
    assert demandes == [("classification", None, "production"), ("classification", 7, None)]
    assert {x["llm_prompt_version"] for x in fin.lignes if x["ID"] in IDS_LLM} == {7}
    assert "prompt Langfuse « classification » version 7" in fin.journal


def test_prompt_local_modifie(banc, tmp_path, monkeypatch):
    """Copie locale modifiée entre la création et la reprise d'un run : la reprise refuse."""
    for nom in ("FICHIER_TEXTE", "FICHIER_CONFIG"):
        copie = tmp_path / getattr(llm.prompt, nom).name
        copie.write_text(getattr(llm.prompt, nom).read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setattr(llm.prompt, nom, copie)
    debut = banc.lancer("--no-llm")
    assert read_run_info(banc.con, debut.dossier)["prompt"]["source"] == "fichier"
    llm.prompt.FICHIER_TEXTE.write_text(llm.prompt.FICHIER_TEXTE.read_text(encoding="utf-8") + "\nNouvelle règle.",
                                        encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match="Le prompt a changé depuis la création du run"):
        banc.lancer(resume=debut.run_id)
    assert banc.garde.compte["couples"] == 0


def test_traces_langfuse(langfuse_memoire, banc):
    """Une trace par couple, dans la session du run : appels au modèle (reliés à la version du prompt)
    et recherches, avec ce que le modèle a lu ; son lien est dans la sortie."""
    exportateur, _ = langfuse_memoire
    r = banc.lancer("--limit", "2", "--prompt-source", "langfuse")
    outils.verifier_run_complet(banc, r)
    traces = spans_par_trace(exportateur)
    assert len(traces) == len(IDS_LLM)
    for trace_id, spans in traces.items():
        attributs = [dict(s.attributes) for s in spans]
        types = [a["langfuse.observation.type"] for a in attributs]
        assert sorted(types) == ["agent", "generation", "generation", "tool"], types
        assert {a["session.id"] for a in attributs} == {r.run_id}
        racine = next(a for a in attributs if a["langfuse.observation.type"] == "agent")
        nom = json.loads(racine["langfuse.observation.input"])["libelle"]
        assert json.loads(racine["langfuse.observation.output"])["code"] == CODES_FAUX_LLM[nom]
        generations = [a for a in attributs if a["langfuse.observation.type"] == "generation"]
        assert {a["langfuse.observation.prompt.version"] for a in generations} == {7}
        outil = next(a for a in attributs if a["langfuse.observation.type"] == "tool")
        assert json.loads(outil["langfuse.observation.input"])["query"] == nom
        lu = json.loads(outil["langfuse.observation.output"])["texte_pour_le_modele"]
        seconde = max(generations, key=lambda a: len(a["langfuse.observation.input"]))
        assert {"role": "tool", "tool_call_id": "1", "content": lu} in json.loads(seconde["langfuse.observation.input"])["messages"]
        ligne = next(x for x in r.lignes if x["MAG_DEP"] == nom)
        assert ligne["llm_trace_url"] == f"http://127.0.0.1:9/project/projet-test/traces/{trace_id:032x}"
        assert ligne["llm_prompt_version"] == 7
    assert all(x["llm_trace_url"] is None for x in r.lignes if x["ID"] not in IDS_LLM)


def test_traces_recherche_refusee(langfuse_memoire, banc, insatiable):
    """Les recherches demandées au-delà du maximum apparaissent dans la trace, en avertissement."""
    exportateur, _ = langfuse_memoire
    banc.lancer("--limit", "1", "--max-searches", "3", "--prompt-source", "langfuse")
    outils_ = [dict(s.attributes) for s in exportateur.get_finished_spans()
               if s.attributes.get("langfuse.observation.type") == "tool"]
    assert len(outils_) == 4  # 2 tours de 2 demandes : 3 recherches faites, 1 refusée
    assert [a.get("langfuse.observation.level") for a in outils_].count("WARNING") == 1


# --------------------------------------------------------------------------------------
# Garde-fou de coût et nettoyage
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("quoi", ["couples", "appels", "recherches"])
def test_plafond(banc, quoi):
    """Un plafond atteint traverse les « except Exception » du pipeline, et plus rien ne part ensuite."""
    motifs = []
    banc.garde.quand_arret = motifs.append
    banc.garde.plafonds[quoi] = 1
    with pytest.raises(PlafondAtteint, match=f"plafond de 1 {quoi} atteint"):
        banc.lancer("--workers", "1")
    assert banc.garde.compte[quoi] == 1 and motifs
    avant = dict(banc.garde.compte)
    with pytest.raises(PlafondAtteint, match="tests arrêtés"):
        banc.lancer()
    assert banc.garde.compte == avant


def test_bilan():
    """Le détail par test s'additionne aux totaux ; sans --reel, le bilan dit qu'il n'y a eu aucune dépense."""
    garde = Garde(dict(outils.PLAFONDS))
    def appel(client, stats, **_):
        return Objet(usage=Objet(total_tokens=100))
    for test, quoi, n in (("test_15_petit_run_complet", "couples", 2), ("test_15_petit_run_complet", "appels", 4),
                          ("test_12_recherche", "recherches", 1), ("test_15_petit_run_complet", "recherches", 2)):
        garde.test_courant = test
        for _ in range(n):
            if quoi == "appels":
                garde.appel(appel)(None, None)
            elif quoi == "recherches":
                garde.recherche(lambda q, n: {"credits": 1})("q", 10 if test.startswith("test_15") else 5)
            else:
                garde.couple(lambda *_: None)()
    garde.depenses("test_17_cache")
    garde.credit_lu, garde.credit_debut, garde.credit_fin = True, 51586, 51583
    lignes = [t for t, _ in outils.lignes_du_bilan(garde, True, "reel", 0, ["crédit bas"])]
    texte = "\n".join(lignes)
    assert "Magasins envoyés au LLM      2   (plafond 10)" in texte and "400 tokens" in texte and "3 crédit(s)" in texte
    detail = [ligne.split() for ligne in lignes if ligne.startswith("  1")]
    assert [d[0] for d in detail] == ["12", "15", "17"]  # dans l'ordre des tests
    assert detail[1][-6:] == ["2", "4", "400", "2", "10,", "10"]
    assert "Crédit Serper : 51 586 au début, 51 583 à la fin." in texte and "  - crédit bas" in texte

    rien = outils.lignes_du_bilan(Garde(dict.fromkeys(outils.PLAFONDS, 0)), False, "reseau", 8, [])
    assert [t for t, _ in rien] == ["Aucune dépense : niveau « reseau », 8 test(s) payant(s) ou réseau non lancé(s). "
                                    "Avant un run : uv run pytest --reel", "", "Alertes : aucune."]


def test_sans_reel_rien_ne_part():
    garde = Garde(dict.fromkeys(outils.PLAFONDS, 0))
    for enveloppe, args in ((garde.couple, ([],)), (garde.appel, (None, None)), (garde.recherche, ("q", 5))):
        with pytest.raises(PlafondAtteint, match="il faut --reel"):
            enveloppe(lambda *_, **__: pytest.fail("appel parti"))(*args)


def test_garde_installee():
    """Le garde-fou de la session est bien sur les fonctions que le pipeline appelle."""
    for actuelle, origine in ((llm.classification.run_agent, outils.AGENT), (llm.websearch._create, outils.CREATE),
                              (PROVIDERS["serper"], outils.SERPER), (run.PROVIDERS["serper"], outils.SERPER)):
        assert actuelle is not origine and actuelle.__qualname__.startswith("Garde.")


def test_restes_a_supprimer():
    """Seuls les dossiers de test de plus de 24 h sont supprimés au lancement suivant."""
    noms = ["tests_20261214T100000Z_0123abcd", "tests_20261216T090000Z_0123abcd", "tests_20270101T000000Z_0123abcd",
            "donnees_a_garder", "tests_20261214T100000Z"]
    fichiers = [f"{outils.TESTS_DIR}/{n}/runs/x.parquet" for n in noms] + [f"{outils.S3_DIR}/runs/{noms[0]}/x.parquet"]
    assert outils.restes(fichiers, datetime(2026, 12, 16, 10, tzinfo=timezone.utc)) == [noms[0]]


@pytest.mark.parametrize("identifiant", ["", ".", "..", "runs", "../runs", "tests_20261214T100000Z_0123abcd/../../runs"])
def test_suppression_refusee(identifiant):
    with pytest.raises(ValueError, match="inattendu"):
        outils.supprimer(None, identifiant)
