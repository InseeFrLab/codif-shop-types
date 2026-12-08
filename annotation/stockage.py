"""
stockage.py : annotations d'un fichier codé, enregistrées en local, et leurs exports.

FICHIER LOCAL : <dossier>/<cle>.jsonl (dossier par défaut : data/annotations/, jamais versionné)
    Une ligne JSON par enregistrement, ajoutée dès que l'annotateur clique (flush + fsync) : rien
    n'est perdu si la page ou le serveur s'arrête. Chaque ligne contient l'état complet d'une ligne
    du fichier codé ; pour une même ligne, le dernier enregistrement l'emporte (les précédents
    forment l'historique). Le JSON est écrit en ASCII (ensure_ascii) : une coupure en plein
    enregistrement ne peut pas tomber au milieu d'un caractère, et la ligne coupée est ignorée à la
    lecture.

ORDRE DES ENREGISTREMENTS
    La page envoie un compteur `seq` (croissant) avec un identifiant `chargement` (un par ouverture
    de la page). Pour une même ligne et un même chargement, un enregistrement plus ancien que le
    dernier accepté est refusé : deux clics rapprochés ne peuvent pas s'inverser.

RATTACHEMENT
    Un enregistrement est rattaché à la ligne `ligne` (numéro de ligne dans le fichier) si son
    libellé, sa commune et son identifiant sont ceux de cette ligne ; sinon il est « orphelin »
    (compté, non exporté). S'il a été fait pour un autre code que le code actuel de la ligne (run
    repris entre-temps), il est « périmé » : à refaire, non exporté.

EXPORT
    Une ligne par verdict rattaché et non périmé : colonnes d'entrée (avec leur type), colonnes du
    pipeline utiles à l'évaluation, puis colonnes de l'annotation (COLONNES_ANNOTATION).
"""

import json
import os
import re
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

VERDICTS = ("juste", "faux", "doute")
ORDRES = ("fichier", "cible")
COMMENTAIRE_MAX = 2000

# Colonnes du pipeline reprises dans l'export (NULL si absentes du fichier codé), avec leur type.
COLONNES_PIPELINE = {
    "code": "VARCHAR", "store_type": "VARCHAR", "method": "VARCHAR",
    "regex_status": "VARCHAR", "regex_rules": "VARCHAR", "regex_tier": "VARCHAR",
    "regex_candidate_codes": "VARCHAR", "llm_model": "VARCHAR", "llm_search_provider": "VARCHAR",
    "llm_websearch": "BOOLEAN", "llm_search_count": "INTEGER", "llm_confidence": "VARCHAR",
    "coherence_codes": "VARCHAR",
}
# Colonnes ajoutées par l'annotation.
COLONNES_ANNOTATION = {
    "verdict": "VARCHAR", "code_attendu": "VARCHAR", "libelle_attendu": "VARCHAR",
    "commentaire": "VARCHAR", "annotateur": "VARCHAR", "horodatage": "VARCHAR",
    "recherche_web": "BOOLEAN", "ordre": "VARCHAR", "run_id": "VARCHAR", "source": "VARCHAR",
}


class ErreurAnnotation(ValueError):
    """Annotation refusée (message en français, affiché tel quel)."""


# --------------------------------------------------------------------------------------
# Fichier local
# --------------------------------------------------------------------------------------
def nom_annotateur(annotateur: str) -> str:
    """Nom utilisable dans un chemin : 'Jean Dupont' -> 'jean_dupont'."""
    s = unicodedata.normalize("NFKD", annotateur)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:40]
    if not s:
        raise ErreurAnnotation("nom d'annotateur vide ou illisible")
    return s


def ajouter(path: Path, rec: dict) -> None:
    """Ajoute un enregistrement au JSONL, sur disque avant de rendre la main (flush + fsync)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ligne = json.dumps(rec, ensure_ascii=True) + "\n"
    with open(path, "ab") as f:
        # Si un arrêt brutal a coupé la dernière ligne, on repart sur une nouvelle ligne.
        if f.tell() > 0:
            with open(path, "rb") as g:
                g.seek(-1, os.SEEK_END)
                if g.read(1) != b"\n":
                    f.write(b"\n")
        f.write(ligne.encode("ascii"))
        f.flush()
        os.fsync(f.fileno())


def lire(path: Path) -> list[dict]:
    """Enregistrements du JSONL, dans l'ordre ; une ligne illisible (coupée) est ignorée."""
    if not path.exists():
        return []
    records = []
    for brute in path.read_bytes().split(b"\n"):
        try:
            rec = json.loads(brute.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(rec, dict) and isinstance(rec.get("ligne"), int):
            records.append(rec)
    return records


def plus_recent_refuse(dernier: dict | None, rec: dict) -> bool:
    """True si `rec` est plus ancien que `dernier` (même chargement de la page, seq inférieur)."""
    return bool(
        dernier and rec.get("chargement") and dernier.get("chargement") == rec.get("chargement")
        and isinstance(dernier.get("seq"), int) and isinstance(rec.get("seq"), int)
        and rec["seq"] < dernier["seq"]
    )


def derniers(records: list[dict]) -> dict[int, dict]:
    """{ligne: dernier enregistrement accepté} (même règle que l'écriture, pour un fichier ancien)."""
    out: dict[int, dict] = {}
    for rec in records:
        if not plus_recent_refuse(out.get(rec["ligne"]), rec):
            out[rec["ligne"]] = rec
    return out


# --------------------------------------------------------------------------------------
# Rattachement et validation
# --------------------------------------------------------------------------------------
def identite(ligne: dict) -> tuple[str, str, str]:
    return (ligne["libelle"], ligne["commune"], ligne["id"])


def rattacher(lignes: list[dict], records: list[dict]) -> tuple[dict[int, dict], list[dict]]:
    """Rattache les derniers enregistrements aux lignes. Renvoie ({i: rec}, orphelins).

    Chaque rec rattaché reçoit `perimee` (fait pour un autre code que le code actuel).
    """
    annotations, orphelins = {}, []
    for i, rec in derniers(records).items():
        if 0 <= i < len(lignes) and identite(lignes[i]) == (rec.get("libelle"), rec.get("commune"), rec.get("id")):
            annotations[i] = {**rec, "perimee": (rec.get("code_pipeline") or "") != lignes[i]["code"]}
        else:
            orphelins.append(rec)
    return annotations, orphelins


def valider(ligne: dict, i: int, corps: dict, nomenclature: dict[str, str]) -> dict:
    """Construit l'enregistrement d'une annotation à partir de la requête, ou lève ErreurAnnotation.

    Les champs qui décrivent la ligne viennent du fichier chargé, jamais de la page.
    """
    verdict = corps.get("verdict")
    if verdict not in (*VERDICTS, None):
        raise ErreurAnnotation(f"verdict inconnu : {verdict!r}")
    code = ligne["code"]
    code_attendu = str(corps.get("code_attendu") or "").strip()
    if code_attendu and code_attendu not in nomenclature:
        raise ErreurAnnotation(f"le code {code_attendu!r} n'existe pas dans la nomenclature")
    if verdict == "juste":
        if not code or code not in nomenclature:
            raise ErreurAnnotation("pas de code valide à approuver : choisir Faux et le code attendu")
        code_attendu = code
    elif verdict == "faux" and code_attendu and code_attendu == code:
        raise ErreurAnnotation("le code attendu est celui du pipeline : choisir Juste")
    commentaire = str(corps.get("commentaire") or "").strip()
    if len(commentaire) > COMMENTAIRE_MAX:
        raise ErreurAnnotation(f"commentaire trop long (plus de {COMMENTAIRE_MAX} caractères)")
    annotateur = str(corps.get("annotateur") or "").strip()
    if not annotateur or len(annotateur) > 80:
        raise ErreurAnnotation("indiquer le nom de l'annotateur (80 caractères au plus)")
    ordre = corps.get("ordre") if corps.get("ordre") in ORDRES else "cible"
    seq = corps.get("seq")
    return {
        "v": 1, "ligne": i, "id": ligne["id"], "libelle": ligne["libelle"], "commune": ligne["commune"],
        "code_pipeline": code, "method": ligne["method"],
        "verdict": verdict, "code_attendu": code_attendu if verdict else "",
        "libelle_attendu": nomenclature.get(code_attendu, "") if verdict else "",
        "commentaire": commentaire, "annotateur": annotateur,
        "horodatage": datetime.now().astimezone().isoformat(timespec="seconds"),
        "chargement": str(corps.get("chargement") or "")[:40], "seq": seq if isinstance(seq, int) else None,
        "recherche_web": bool(corps.get("recherche_web")), "ordre": ordre, "origine": "local",
    }


# --------------------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------------------
def a_exporter(annotations: dict[int, dict]) -> list[dict]:
    """Enregistrements exportés : verdict posé, non périmé, dans l'ordre des lignes."""
    return [annotations[i] for i in sorted(annotations) if annotations[i].get("verdict") and not annotations[i]["perimee"]]


def ecrire_export(con, copie: Path, entree: list[str], colonnes: set[str], records: list[dict],
                  meta: dict, dest: str, fmt: str = "parquet") -> int:
    """Écrit l'export (Parquet ou CSV `;`) dans `dest` (local ou s3://). Renvoie le nombre de lignes.

    Les colonnes d'entrée et du pipeline sont relues dans la copie locale du fichier codé (types
    d'origine), jointe sur le numéro de ligne aux annotations passées par un JSONL temporaire
    (même méthode que run.write_parquet_output).
    """
    if "'" in str(copie) or "'" in dest:
        raise ValueError(f"chemin inattendu : {dest!r}")
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", encoding="utf-8", delete=False) as tmp:
        for rec in records:
            valeurs = {c: rec.get(c) for c in COLONNES_ANNOTATION}
            valeurs.update(run_id=meta.get("run_id"), source=meta.get("source"))
            valeurs = {c: (None if v == "" else v) for c, v in valeurs.items()}
            tmp.write(json.dumps({"ligne": rec["ligne"], **valeurs}, ensure_ascii=True) + "\n")
    try:
        types = {"ligne": "BIGINT", **COLONNES_ANNOTATION}
        cols_sql = "{" + ", ".join(f"'{c}': '{t}'" for c, t in types.items()) + "}"
        q = lambda c: '"' + c.replace('"', '""') + '"'
        pipeline = ", ".join(f"s.{q(c)}" if c in colonnes else f"CAST(NULL AS {t}) AS {q(c)}"
                             for c, t in COLONNES_PIPELINE.items())
        entree_sql = ", ".join(f"s.{q(c)}" for c in entree)
        annot = ", ".join(f"a.{q(c)}" for c in COLONNES_ANNOTATION)
        options = "FORMAT csv, HEADER, DELIMITER ';'" if fmt == "csv" else "FORMAT parquet"
        con.execute(f"""
            COPY (
                SELECT a.ligne, {entree_sql}, {pipeline}, {annot}
                FROM read_parquet(?, file_row_number = true) s
                JOIN read_json(?, format = 'newline_delimited', columns = {cols_sql}) a
                  ON s.file_row_number = a.ligne
                ORDER BY a.ligne
            ) TO '{dest}' ({options})
        """, [str(copie), tmp.name])
    finally:
        os.unlink(tmp.name)
    return len(records)


def records_depuis_export(rows: list[dict], lignes: list[dict], col_label: str, col_city: str) -> list[dict]:
    """Enregistrements reconstruits depuis un export (pour reprendre son travail dans un autre service).

    Une ligne de l'export n'est reprise que si son libellé et sa commune sont ceux de la ligne de
    même numéro dans le fichier ouvert.
    """
    out = []
    for r in rows:
        i = r.get("ligne")
        if not isinstance(i, int) or not 0 <= i < len(lignes) or not r.get("verdict"):
            continue
        ligne = lignes[i]
        if ((r.get(col_label) or "").strip(), (r.get(col_city) or "").strip()) != (ligne["libelle"], ligne["commune"]):
            continue
        out.append({
            "v": 1, "ligne": i, "id": ligne["id"], "libelle": ligne["libelle"], "commune": ligne["commune"],
            "code_pipeline": r.get("code") or "", "method": r.get("method") or "",
            "verdict": r["verdict"], "code_attendu": r.get("code_attendu") or "",
            "libelle_attendu": r.get("libelle_attendu") or "", "commentaire": r.get("commentaire") or "",
            "annotateur": r.get("annotateur") or "", "horodatage": r.get("horodatage") or "",
            "chargement": "", "seq": None, "recherche_web": bool(r.get("recherche_web")),
            "ordre": r.get("ordre") or "cible", "origine": "s3",
        })
    return out
