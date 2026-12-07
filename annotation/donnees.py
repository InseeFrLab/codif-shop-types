"""
donnees.py : lecture d'un fichier codé par run.py, et tout ce que la page affiche pour le relire.

    - lister_runs        : sorties de run.py trouvées dans un dossier de runs (S3 ou local)
    - ouvrir             : copie locale du fichier codé, lecture des lignes, options du run (run.json)
    - Nomenclature       : codes, libellés, exemples annotés et arbre 1 -> 11 -> 111
    - detail             : tout ce qui explique le code d'une ligne (règles regex, trace du LLM...)

COPIE LOCALE
    À la première ouverture, le fichier codé est copié dans <dossier>/fichiers/<cle>.parquet ; les
    ouvertures suivantes relisent cette copie (on peut donc annoter même si le jeton S3 a expiré).
    « Recharger » recopie la source (par exemple après un --resume du run).

RÈGLES REGEX
    Les identifiants de règles (412-03A) sont renumérotés quand on insère une règle : ceux d'un run
    ancien peuvent désigner d'autres règles aujourd'hui. On recalcule donc l'explication avec les
    règles actuelles (rules.coder) et on signale les différences avec ce que le run a enregistré.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from common.coherence import cle as cle_coherence
from common.paths import ROOT
from common.run_cache import exists, is_s3, list_files, read_run_info
from common.s3 import read_bytes
from llm.classification import DEFAULT_NOMENCLATURE, load_examples, load_nomenclature
from rules.rules import REGLES, coder, normaliser
from run import ADDED_COLUMNS, RUN_OPTIONS

BUCKET = "s3://projet-budget-famille/"
RUN_ID = re.compile(r"^run_\d{8}_\d{4}_\d{2}(?:_[0-9a-f]{4})?$")
# Frontières floues connues de la nomenclature (docs/methodologie.qmd, « Limites connues »).
FRONTIERES = {"313": "314", "314": "313", "239": "659", "659": "239", "114": "322", "322": "114"}
NIVEAUX = {0: "composé prioritaire", 1: "mot spécifique", 2: "mot générique"}
STATUTS_REGEX = ("code", "ambigu", "aucune")
# Drapeaux de relecture, dans l'ordre de priorité (le rang du premier drapeau donne la priorité).
DRAPEAUX = ("erreur", "abstention_99", "confiance_basse", "code_parent", "sans_recherche", "coherence",
            "tier_B", "frontiere", "code_inconnu", "regles_modifiees")


class ErreurOuverture(ValueError):
    """Fichier refusé ou illisible (message en français). `colonnes` : pour choisir les colonnes."""

    def __init__(self, message: str, colonnes: list[str] | None = None, statut: int = 400):
        super().__init__(message)
        self.colonnes, self.statut = colonnes, statut


# --------------------------------------------------------------------------------------
# Nomenclature
# --------------------------------------------------------------------------------------
@dataclass
class Nomenclature:
    source: str
    libelles: dict[str, str]                       # {code: libellé}, dans l'ordre du fichier
    exemples: dict[str, list[str]]
    avertissement: str = ""
    parents: dict[str, str | None] = field(default_factory=dict)
    enfants: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self):
        codes = list(self.libelles)
        for c in codes:
            # parent = le plus long autre code qui est un préfixe (1 -> 11 -> 111 ; 99 est une racine)
            prefixes = [p for p in codes if p != c and c.startswith(p)]
            self.parents[c] = max(prefixes, key=len) if prefixes else None
        self.enfants = {c: [d for d in codes if self.parents[d] == c] for c in codes}

    def chemin(self, code: str) -> list[dict]:
        """Le code et ses regroupements, du plus large au plus précis."""
        out = []
        while code in self.libelles:
            out.append({"code": code, "libelle": self.libelles[code]})
            code = self.parents[code]
        return out[::-1]

    def json(self) -> dict:
        return {
            "source": self.source, "avertissement": self.avertissement, "frontieres": FRONTIERES,
            "codes": [{"code": c, "libelle": lib, "parent": self.parents[c], "enfants": self.enfants[c],
                       "exemples": self.exemples.get(c, [])} for c, lib in self.libelles.items()],
        }


def charger_nomenclature(path: str, dossier: Path) -> Nomenclature:
    """Lit la nomenclature (S3 ou locale) ; une copie locale sert si le S3 ne répond plus."""
    copie = dossier / "fichiers" / ("nmcl_" + hashlib.md5(path.encode()).hexdigest()[:8] + "_" + Path(path).name)
    avertissement = ""
    if is_s3(path):
        try:
            contenu = read_bytes(path)
            copie.parent.mkdir(parents=True, exist_ok=True)
            tmp = copie.with_suffix(".tmp")
            tmp.write_bytes(contenu)
            os.replace(tmp, copie)
        except Exception as e:  # S3 injoignable, jeton expiré, AWS_* absentes
            if not copie.exists():
                raise
            avertissement = f"nomenclature relue dans la copie locale (S3 indisponible : {type(e).__name__})"
        lu = str(copie)
    else:
        lu = path
    exemples = load_examples(lu)
    if not exemples:
        avertissement = avertissement or "cette nomenclature n'a pas d'exemples annotés"
    return Nomenclature(path, load_nomenclature(lu), exemples, avertissement)


# --------------------------------------------------------------------------------------
# Chemins et liste des runs
# --------------------------------------------------------------------------------------
def valider_chemin(chemin: str, racines: list[Path]) -> str:
    """Chemin d'un fichier codé accepté : Parquet, sur le bucket du projet ou sous une racine locale."""
    chemin = (chemin or "").strip()
    if not chemin.endswith(".parquet"):
        raise ErreurOuverture("le fichier doit être un Parquet (.parquet)")
    if re.search(r"[*?\[\]{}'\"]", chemin) or "/../" in f"/{chemin}/":
        raise ErreurOuverture("chemin refusé (joker, guillemet ou '..')")
    if is_s3(chemin):
        if not chemin.startswith(BUCKET):
            raise ErreurOuverture(f"seuls les fichiers de {BUCKET} sont acceptés")
        return chemin
    p = Path(chemin)
    p = (p if p.is_absolute() else ROOT / p).resolve()
    if not any(p.is_relative_to(r.resolve()) for r in racines):
        raise ErreurOuverture("fichier local refusé : il doit être dans le dépôt ou dans un dossier de runs local")
    if not p.is_file():
        raise ErreurOuverture(f"fichier introuvable : {p}")
    return str(p)


def dossier_run(source: str) -> tuple[str | None, str | None]:
    """(run_id, dossier du run) si le fichier est dans un dossier de run, sinon (None, None)."""
    dossier, _ = source.rstrip("/").rsplit("/", 1)
    nom = dossier.rsplit("/", 1)[-1]
    return (nom, dossier) if RUN_ID.match(nom) else (None, None)


def cle_fichier(source: str, run_id: str | None) -> str:
    nom = Path(source).name.removesuffix(".parquet")
    cle = f"{run_id}__{nom}" if run_id else f"{nom}__{hashlib.md5(source.encode()).hexdigest()[:8]}"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", cle)


def lister_runs(con, runs_dir: str) -> list[dict]:
    """Runs d'un dossier : sortie (si elle existe), nombre de lignes et options lues dans run.json."""
    runs_dir = runs_dir.rstrip("/")
    sorties = list_files(con, f"{runs_dir}/*/*_coded.parquet")
    jsons = list_files(con, f"{runs_dir}/*/run.json")
    infos = {}
    if jsons:
        cur = con.execute("SELECT * FROM read_json(?, union_by_name = true, filename = true)", [jsons])
        noms = [d[0] for d in cur.description]
        for r in cur.fetchall():
            info = dict(zip(noms, r))
            infos[info["filename"].rsplit("/", 2)[-2]] = info
    n_lignes = dict(con.execute("SELECT file_name, num_rows FROM parquet_file_metadata(?)", [sorties]).fetchall()) if sorties else {}
    runs = {}
    for f in sorties:
        run_id = f.rsplit("/", 2)[-2]
        runs.setdefault(run_id, []).append(f)
    out = []
    for run_id in set(runs) | set(infos):
        info = infos.get(run_id, {})
        for sortie in runs.get(run_id, [None]):
            out.append({
                "run_id": run_id, "dossier": f"{runs_dir}/{run_id}", "sortie": sortie,
                "nom": Path(sortie).name if sortie else None, "n_lignes": n_lignes.get(sortie),
                "date": date_run(run_id), "run_json": bool(info), "complete": info.get("complete"),
                "fournisseur": info.get("search_provider"), "recherche_forcee": info.get("force_search"),
                "websearch": info.get("websearch"), "entree": info.get("input"),
            })
    return sorted(out, key=lambda r: (r["date"] or "", r["run_id"]), reverse=True)


def date_run(run_id: str) -> str | None:
    """run_04122026_1512_18_8d88 -> '2026-12-04 15:12:18' (triable)."""
    m = re.match(r"run_(\d{2})(\d{2})(\d{4})_(\d{2})(\d{2})_(\d{2})", run_id)
    return f"{m[3]}-{m[2]}-{m[1]} {m[4]}:{m[5]}:{m[6]}" if m else None


# --------------------------------------------------------------------------------------
# Ouverture d'un fichier codé
# --------------------------------------------------------------------------------------
@dataclass
class Fichier:
    cle: str
    source: str
    copie: Path
    run_id: str | None
    run_dir: str | None
    run_info: dict
    col_label: str
    col_city: str
    col_id: str | None
    tiers: tuple[str, ...]
    nomenclature: str
    entree: list[str]               # colonnes d'entrée (tout sauf les colonnes ajoutées par run.py)
    colonnes: set[str]
    absentes: list[str]             # colonnes de run.py absentes de ce fichier (ancien format)
    lignes: list[dict]              # valeurs brutes (JSON) + libelle, commune, id, code, method
    groupes: dict[str, list[int]]   # libellés équivalents (clé de cohérence) -> lignes, si >= 2
    avertissements: list[str]


def valeur_json(v):
    return v if v is None or isinstance(v, (bool, int, float, str)) else str(v)


def copier_localement(con, source: str, copie: Path, recharger: bool) -> str:
    """Copie la source dans `copie` (sauf si elle existe déjà et qu'on ne recharge pas)."""
    if copie.exists() and not recharger:
        return ""
    if "'" in str(copie):
        raise ValueError(f"chemin inattendu : {copie}")
    copie.parent.mkdir(parents=True, exist_ok=True)
    tmp = copie.with_name(copie.name + ".tmp")
    try:
        con.execute(f"COPY (SELECT * FROM read_parquet(?)) TO '{tmp}' (FORMAT parquet)", [source])
    except Exception as e:
        tmp.unlink(missing_ok=True)
        if copie.exists():  # rechargement impossible : on garde la copie
            return f"rechargement impossible ({type(e).__name__}) : copie locale conservée"
        raise
    os.replace(tmp, copie)
    return ""


def ouvrir(con, source: str, dossier: Path, nomenclature_defaut: str | None, cle: str | None = None,
           col_label: str | None = None, col_city: str | None = None, recharger: bool = False) -> Fichier:
    """Ouvre un fichier codé : copie locale, options du run, lignes et drapeaux."""
    run_id, run_dir = dossier_run(source)
    cle = cle or cle_fichier(source, run_id)
    copie = dossier / "fichiers" / f"{cle}.parquet"
    avertissements = [a for a in [copier_localement(con, source, copie, recharger)] if a]

    run_info = {}
    if run_dir:
        try:
            if exists(con, f"{run_dir}/run.json"):
                run_info = {k: valeur_json(v) if not isinstance(v, list) else v for k, v in read_run_info(con, run_dir).items()}
        except Exception as e:  # S3 indisponible : la copie locale suffit pour annoter
            avertissements.append(f"run.json illisible ({type(e).__name__}) : options par défaut")
    if not run_info:
        avertissements.append("pas de run.json : options du run par défaut (colonnes MAG_DEP / COM_DEP, tiers A B)")
    col_label = col_label or run_info.get("col_label") or RUN_OPTIONS["col_label"]
    col_city = col_city or run_info.get("col_city") or RUN_OPTIONS["col_city"]
    tiers = tuple(run_info.get("tiers") or RUN_OPTIONS["tiers"])
    nmcl = run_info.get("nomenclature") or nomenclature_defaut or DEFAULT_NOMENCLATURE

    cur = con.execute("SELECT * FROM read_parquet(?, file_row_number = true) ORDER BY file_row_number", [str(copie)])
    noms = [d[0] for d in cur.description]
    colonnes = set(noms) - {"file_row_number"}
    if "code" not in colonnes:
        raise ErreurOuverture("ce fichier n'a pas de colonne code : ce n'est pas une sortie de run.py")
    manquantes = [c for c in (col_label, col_city) if c not in colonnes]
    if manquantes:
        raise ErreurOuverture(f"colonne(s) {', '.join(manquantes)} introuvable(s) : choisir les colonnes du libellé et de la commune",
                              colonnes=sorted(colonnes - set(ADDED_COLUMNS)), statut=422)
    entree = [c for c in noms if c not in ADDED_COLUMNS and c != "file_row_number"]
    absentes = [c for c in ADDED_COLUMNS if c not in colonnes]
    rows = [dict(zip(noms, map(valeur_json, r))) for r in cur.fetchall()]
    ids = [r.get("ID") for r in rows]
    col_id = "ID" if "ID" in colonnes and None not in ids and len(set(ids)) == len(ids) else None

    lignes, groupes = [], {}
    for i, r in enumerate(rows):
        r.pop("file_row_number", None)
        ligne = {
            **r, "libelle": str(r.get(col_label) or "").strip(), "commune": str(r.get(col_city) or "").strip(),
            "id": str(r[col_id]) if col_id else "", "code": str(r.get("code") or ""),
            "method": str(r.get("method") or ""),
        }
        lignes.append(ligne)
        groupes.setdefault(cle_coherence(ligne["libelle"]), []).append(i)
    groupes = {k: v for k, v in groupes.items() if k and len(v) >= 2}
    return Fichier(cle, source, copie, run_id, run_dir, run_info, col_label, col_city, col_id, tiers, nmcl,
                   entree, colonnes, absentes, lignes, groupes, avertissements)


# --------------------------------------------------------------------------------------
# Résumé (liste) et drapeaux de relecture
# --------------------------------------------------------------------------------------
def vrai(v) -> bool | None:
    if v is None or v == "":
        return None
    return v if isinstance(v, bool) else str(v).lower() in ("true", "1")


def nombre(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def regex_actuelle(ligne: dict, tiers: tuple[str, ...]) -> dict:
    """Résultat des règles actuelles, et différences avec ce que le run a enregistré."""
    actuel = coder(ligne["libelle"], tiers)
    stocke_ids = [x for x in str(ligne.get("regex_rules") or "").split(",") if x]
    differences = []
    if stocke_ids != actuel["regles"]:
        differences.append("ids")
    if ligne["method"] == "regex" and actuel["code"] != ligne["code"]:
        differences.append("code")
    statut = ligne.get("regex_status")
    if statut and statut not in STATUTS_REGEX:
        differences.append("statut_ancien")
    elif statut and statut != actuel["statut"]:
        differences.append("statut")
    return {"actuel": actuel, "differences": differences}


def drapeaux(ligne: dict, nmcl: Nomenclature, fichier: Fichier) -> list[str]:
    m, code = ligne["method"], ligne["code"]
    out = []
    if m == "error":
        out.append("erreur")
    if m == "llm" and code == "99":
        out.append("abstention_99")
    if m == "llm" and ligne.get("llm_confidence") == "basse":
        out.append("confiance_basse")
    if m == "llm" and nmcl.enfants.get(code):
        out.append("code_parent")
    if m == "llm" and (vrai(ligne.get("llm_websearch")) is False or nombre(ligne.get("llm_search_count")) == 0):
        out.append("sans_recherche")
    if ligne.get("coherence_codes"):
        out.append("coherence")
    if m == "regex" and ligne.get("regex_tier") == "B":
        out.append("tier_B")
    if code in FRONTIERES:
        out.append("frontiere")
    if code and code not in nmcl.libelles:
        out.append("code_inconnu")
    if regex_actuelle(ligne, fichier.tiers)["differences"]:
        out.append("regles_modifiees")
    return out


def resume(ligne: dict, i: int, nmcl: Nomenclature, fichier: Fichier) -> dict:
    """Ce que la liste de gauche affiche et filtre pour une ligne."""
    flags = drapeaux(ligne, nmcl, fichier)
    return {
        "i": i, "libelle": ligne["libelle"], "commune": ligne["commune"], "id": ligne["id"],
        "code": ligne["code"], "store_type": nmcl.libelles.get(ligne["code"]) or ligne.get("store_type") or "",
        "method": ligne["method"], "regex_status": ligne.get("regex_status"), "regex_tier": ligne.get("regex_tier"),
        "confiance": ligne.get("llm_confidence"), "websearch": vrai(ligne.get("llm_websearch")),
        "coherence": ligne.get("coherence_codes"), "drapeaux": flags,
        "priorite": min((DRAPEAUX.index(f) for f in flags), default=len(DRAPEAUX)),
        "candidats": [c for c in str(ligne.get("regex_candidate_codes") or "").split(",") if c],
        "texte": " ".join(str(x) for x in (ligne["libelle"], ligne["commune"], ligne["code"],
                                             ligne.get("llm_justification") or "") if x),
    }


# --------------------------------------------------------------------------------------
# Détail d'une ligne
# --------------------------------------------------------------------------------------
def indice_commune(commune: str) -> str | None:
    c = commune.strip()
    if not c:
        return "commune absente : la recherche porte sur le libellé seul"
    if c.upper() == "FRANCE":
        return "pays seulement : ne situe pas l'enseigne"
    if re.fullmatch(r"\d{5}", c):
        return "code postal"
    if re.fullmatch(r"\d{2,3}|2[AB]", c, flags=re.I):
        return "numéro de département probable : ne situe que vaguement"
    return None


def expliquer_regex(ligne: dict, tiers: tuple[str, ...], nmcl: Nomenclature) -> dict:
    """Règles actuelles qui reconnaissent le libellé (avec la position reconnue), gagnantes d'après coder()."""
    norm = normaliser(ligne["libelle"])
    rx = regex_actuelle(ligne, tiers)
    gagnantes = set(rx["actuel"]["regles"])
    touchees = []
    for r in REGLES:
        if r.tier not in tiers:
            continue
        m = r.motif.search(norm)
        if m:
            touchees.append({
                "id": r.id, "code": r.code, "libelle_code": nmcl.libelles.get(r.code, ""),
                "niveau": r.niveau, "niveau_texte": NIVEAUX.get(r.niveau, str(r.niveau)), "tier": r.tier,
                "ref": r.ref, "motif": r.motif.pattern, "debut": m.start(), "fin": m.end(), "gagnante": r.id in gagnantes,
            })
    par_id = {r.id: r for r in REGLES}
    stocke_ids = [x for x in str(ligne.get("regex_rules") or "").split(",") if x]
    return {
        "normalise": norm,
        "stocke": {"statut": ligne.get("regex_status"), "regles": stocke_ids, "tier": ligne.get("regex_tier"),
                   "candidats": [c for c in str(ligne.get("regex_candidate_codes") or "").split(",") if c]},
        "stockees_aujourdhui": [{"id": x, "code": par_id[x].code, "ref": par_id[x].ref} if x in par_id else {"id": x, "code": None, "ref": "règle inexistante aujourd'hui"}
                                for x in stocke_ids],
        "actuel": rx["actuel"], "differences": rx["differences"], "touchees": touchees,
    }


def url_sure(url) -> str | None:
    """Une URL n'est rendue cliquable que si elle est en http(s)."""
    return url if isinstance(url, str) and urlsplit(url).scheme in ("http", "https") else None


def lire_trace(ligne: dict, colonnes: set[str]) -> dict:
    """Recherches web du LLM telles que le modèle les a lues (colonne trace_json)."""
    if "trace_json" not in colonnes:
        requetes = [q for q in str(ligne.get("llm_queries") or "").split(" | ") if q]
        return {"source": "llm_queries", "recherches": [{"requete": q, "resultats": []} for q in requetes]}
    brut = ligne.get("trace_json")
    if not brut:
        return {"source": "trace_json", "recherches": []}
    try:
        recherches = json.loads(brut)
        assert isinstance(recherches, list)
    except (ValueError, AssertionError):
        return {"source": "illisible", "brut": str(brut), "recherches": []}
    out = []
    for s in recherches:
        if not isinstance(s, dict):
            continue
        resultats = []
        for r in s.get("resultats") or []:
            if isinstance(r, dict):
                url = url_sure(r.get("url"))
                resultats.append({"titre": str(r.get("titre") or ""), "url": url,
                                  "domaine": urlsplit(url).netloc if url else str(r.get("url") or ""),
                                  "extrait": r.get("extrait"), "moteurs": r.get("moteurs") or []})
        out.append({"requete": str(s.get("requete") or ""), "moteurs_utilises": s.get("moteurs_utilises") or [],
                    "moteurs_en_echec": s.get("moteurs_en_echec") or [], "credits": s.get("credits"),
                    "erreur": s.get("erreur"), "resultats": resultats})
    return {"source": "trace_json", "recherches": out}


def detail(fichier: Fichier, i: int, nmcl: Nomenclature) -> dict:
    ligne = fichier.lignes[i]
    code = ligne["code"]
    voisin = FRONTIERES.get(code)
    return {
        "i": i,
        "entree": {c: ligne.get(c) for c in fichier.entree},
        "indice_commune": indice_commune(ligne["commune"]),
        "code": {"code": code, "libelle": nmcl.libelles.get(code) or ligne.get("store_type") or "",
                 "connu": code in nmcl.libelles, "chemin": nmcl.chemin(code), "exemples": nmcl.exemples.get(code, []),
                 "regroupement": bool(nmcl.enfants.get(code)),
                 "frontiere": {"code": voisin, "libelle": nmcl.libelles.get(voisin, ""), "exemples": nmcl.exemples.get(voisin, [])} if voisin else None},
        "method": ligne["method"], "erreur": ligne.get("error"),
        "regex": expliquer_regex(ligne, fichier.tiers, nmcl),
        "llm": None if ligne["method"] not in ("llm", "error") else {
            "modele": ligne.get("llm_model"), "fournisseur": ligne.get("llm_search_provider"),
            "websearch": vrai(ligne.get("llm_websearch")), "nb_recherches": nombre(ligne.get("llm_search_count")),
            "justification": ligne.get("llm_justification"), "confiance": ligne.get("llm_confidence"),
            "tokens": nombre(ligne.get("llm_tokens")),
        },
        "trace": lire_trace(ligne, fichier.colonnes),
        "equivalents": [{"i": j, "libelle": fichier.lignes[j]["libelle"], "commune": fichier.lignes[j]["commune"],
                         "code": fichier.lignes[j]["code"], "method": fichier.lignes[j]["method"]}
                        for j in fichier.groupes.get(cle_coherence(ligne["libelle"]), []) if j != i],
        "techniques": {c: ligne.get(c) for c in ADDED_COLUMNS if c in fichier.colonnes and c != "trace_json"},
        "absentes": fichier.absentes,
    }
