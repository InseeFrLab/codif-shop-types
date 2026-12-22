"""S3 : jeton, nomenclature, données d'entrée, écriture et suppression, dossier des runs."""

import duckdb
import pytest

import outils
import run
from annotation.donnees import lister_runs
from common.output_cache import resolve_files
from common.run_cache import delete_cache, list_files, load_cache, new_run_id, write_part
from common.s3 import S3_DIR
from llm.classification import DEFAULT_NOMENCLATURE, _read_rows, load_examples

NOMENCLATURE_BRUTE = f"{S3_DIR}/nmcl_magasins.csv"
SANS_PARENT = {"99"}  # « Commerce sans précision », seul code de plusieurs chiffres sans parent

pytestmark = pytest.mark.reseau


@pytest.mark.prerequis("01_identifiants_s3")
def test_03_jeton_s3(con):
    try:
        fichiers = list_files(con, f"{S3_DIR}/nmcl_magasins*.csv")
    except duckdb.Error as e:
        pytest.fail(outils.expliquer_s3(e), pytrace=False)
    # Une liste vide ne prouverait rien : on exige des fichiers connus.
    assert {DEFAULT_NOMENCLATURE, NOMENCLATURE_BRUTE} <= set(fichiers), f"nomenclatures introuvables dans {S3_DIR}/"


@pytest.mark.prerequis("03")
def test_04_nomenclature():
    tables = {}
    for chemin, colonnes in ((DEFAULT_NOMENCLATURE, ["code", "libellé", "exemples"]), (NOMENCLATURE_BRUTE, ["code", "libellé"])):
        lignes = _read_rows(chemin)
        assert lignes and list(lignes[0]) == colonnes, f"colonnes de {chemin} : {list(lignes[0]) if lignes else 'aucune ligne'}"
        codes = [x["code"].strip() for x in lignes]
        assert len(codes) == len(set(codes)), f"codes en double dans {chemin}"
        assert 70 <= len(codes) <= 85, f"{len(codes)} codes dans {chemin}, environ 76 attendus"
        orphelins = [c for c in codes if len(c) > 1 and c[:-1] not in codes and c not in SANS_PARENT]
        assert not orphelins, f"codes sans parent dans {chemin} : {orphelins}"
        tables[chemin] = {x["code"].strip(): x["libellé"].strip() for x in lignes}
    assert tables[DEFAULT_NOMENCLATURE] == tables[NOMENCLATURE_BRUTE], "les deux nomenclatures n'ont pas les mêmes codes et libellés"
    assert load_examples(), "aucun exemple annoté : le prompt serait envoyé sans exemples"


@pytest.mark.prerequis("03")
def test_05_donnees_d_entree(con):
    entrees = list_files(con, f"{S3_DIR}/real-inputs/*.parquet")
    assert entrees, f"aucun fichier à coder dans {S3_DIR}/real-inputs/"
    echantillons = list_files(con, f"{S3_DIR}/samples/*.parquet")
    assert echantillons, f"aucun échantillon dans {S3_DIR}/samples/"
    for chemin in (*entrees, echantillons[-1]):
        with outils.sortie_en_echec():
            libelles, _ = run.read_parquet_input(con, chemin, run.RUN_OPTIONS["col_label"], run.RUN_OPTIONS["col_city"])
        assert any(libelles), f"aucun libellé dans {chemin}"


@pytest.mark.prerequis("03")
def test_06_ecrire_puis_supprimer(con, dossier_s3, tmp_path, capsys):
    """Par les fonctions du pipeline : delete_cache passe par « aws s3 rm »."""
    run_id = new_run_id()
    dossier_run = f"{dossier_s3}/suppression/{run_id}"
    ligne = {"label": "TEST", "city": "", "code": "99", "searches": "[]"}
    chemin = write_part(con, [ligne], f"{dossier_run}/cache")
    assert list_files(con, f"{dossier_run}/cache/*.parquet") == [chemin], "le fichier écrit n'apparaît pas sur le S3"
    cache, _ = load_cache(con, dossier_run, tmp_path / "absent.jsonl")
    assert cache[("TEST", "")]["code"] == "99"
    supprime = delete_cache(con, dossier_run, run_id, tmp_path / "absent.jsonl")
    assert supprime, f"suppression impossible : {capsys.readouterr().err}"
    assert list_files(con, f"{dossier_run}/cache/*.parquet") == [], "le fichier est encore là après aws s3 rm"


@pytest.mark.prerequis("03")
def test_07_dossier_des_runs(con):
    """Comme l'application d'annotation, puis comme --cache avec un identifiant de run."""
    runs_dir = f"{S3_DIR}/runs"
    avec_sortie = [r for r in lister_runs(con, runs_dir) if r["sortie"]]
    assert avec_sortie, f"aucun run avec une sortie dans {runs_dir}/"
    dernier = avec_sortie[0]
    with outils.sortie_en_echec():
        assert dernier["sortie"] in resolve_files(con, [dernier["run_id"]], runs_dir)
