"""
app.py : serveur local de l'application d'annotation (bibliothèque standard + DuckDB).

PRINCIPE
    On ouvre un fichier codé par run.py (un run du S3, un chemin, ou un fichier envoyé depuis
    l'ordinateur), et pour chaque magasin on dit si le code du pipeline est juste, faux ou douteux,
    avec le code attendu et un commentaire. Chaque clic est enregistré tout de suite dans
    data/annotations/<cle>.jsonl (voir stockage.py). Le S3 n'est écrit que par le bouton
    « Exporter vers le S3 » : runs/<run_id>/annotations/annotations_<annotateur>.parquet.

ACCÈS
    Le serveur n'écoute que sur 127.0.0.1 (pas d'authentification) : on l'ouvre par le proxy de
    code-server, https://<service>/proxy/<port>/ (adresse affichée au démarrage). Le proxy retire
    le préfixe /proxy/<port> : la page n'utilise donc que des adresses relatives.

UTILISATION
    uv run -m annotation.app                                   # puis ouvrir l'adresse affichée
    uv run -m annotation.app $S3/runs/<run_id>/<nom>_coded.parquet --annotateur "Prénom Nom"
    uv run -m annotation.app --runs-dir data/runs --nomenclature data/nmcl.csv   # sans S3
"""

import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import duckdb

from annotation import donnees, stockage
from common.paths import DATA_DIR, ROOT
from common.run_cache import is_s3
from common.s3 import S3_DIR

STATIC = Path(__file__).parent / "static"
FICHIERS_STATIQUES = {"": ("index.html", "text/html"), "static/app.js": ("app.js", "text/javascript"), "static/style.css": ("style.css", "text/css")}
LIMITE_JSON = 1 << 20          # 1 Mo
LIMITE_UPLOAD = 200 << 20      # 200 Mo
ENTETE_REQUIS = ("X-Requested-With", "annotation")
VARIABLES_S3 = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL")


class ErreurHttp(Exception):
    def __init__(self, statut: int, message: str, **extra):
        super().__init__(message)
        self.statut, self.message, self.extra = statut, message, extra


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def message_s3(e: Exception) -> str:
    texte = f"{type(e).__name__}: {e}"
    if isinstance(e, KeyError) or "AWS_" in texte:
        return "Variables AWS_* absentes : S3 indisponible."
    if re.search(r"ExpiredToken|InvalidAccessKeyId|InvalidToken|SignatureDoesNotMatch|AccessDenied|\b403\b", texte):
        return ("Accès S3 refusé (jeton probablement expiré). Vos annotations locales sont intactes "
                "(data/annotations/) et le téléchargement fonctionne. Renouvelez les variables AWS_* et relancez le serveur.")
    return "Erreur S3 : " + texte[:300]


# --------------------------------------------------------------------------------------
# État du serveur (un seul fichier ouvert à la fois : une personne par service)
# --------------------------------------------------------------------------------------
class Etat:
    def __init__(self, args):
        self.args = args
        self.dossier = Path(args.dossier).resolve()
        self.verrou = threading.Lock()
        self.s3_ok = all(os.getenv(v) for v in VARIABLES_S3)
        self.message_s3 = "" if self.s3_ok else "Variables AWS_* absentes : fichiers locaux seulement."
        if self.s3_ok:
            from common.s3 import connect
            try:
                self.con = connect()
            except Exception as e:
                self.s3_ok, self.message_s3 = False, message_s3(e)
                self.con = duckdb.connect()
        else:
            self.con = duckdb.connect()
        self.runs_dirs = [args.runs_dir.rstrip("/")]
        local = DATA_DIR / "runs"
        if local.is_dir() and str(local) != self.runs_dirs[0]:
            self.runs_dirs.append(str(local))
        self.racines = [ROOT, self.dossier] + [Path(d) for d in self.runs_dirs if not is_s3(d)]
        self.nomenclatures: dict[str, donnees.Nomenclature] = {}
        self.cache_runs: tuple[float, dict] | None = None
        self.fichier: donnees.Fichier | None = None
        self.nmcl: donnees.Nomenclature | None = None
        self.resumes: list[dict] = []
        self.annotations: dict[int, dict] = {}
        self.orphelins: list[dict] = []

    def curseur(self):
        return self.con.cursor()

    def jsonl(self, cle: str) -> Path:
        return self.dossier / f"{cle}.jsonl"

    def nomenclature(self, path: str) -> donnees.Nomenclature:
        if path not in self.nomenclatures:
            try:
                self.nomenclatures[path] = donnees.charger_nomenclature(path, self.dossier)
            except Exception as e:
                raise ErreurHttp(502, f"nomenclature illisible ({path}) : {message_s3(e) if is_s3(path) else e}")
        return self.nomenclatures[path]

    def ouvrir(self, source: str, cle=None, col_label=None, col_city=None, recharger=False) -> dict:
        cur = self.curseur()
        try:
            f = donnees.ouvrir(cur, source, self.dossier, self.args.nomenclature, cle, col_label, col_city, recharger)
        except donnees.ErreurOuverture as e:
            raise ErreurHttp(e.statut, str(e), colonnes=e.colonnes)
        except (duckdb.Error, KeyError) as e:
            raise ErreurHttp(502, message_s3(e) if is_s3(source) else f"fichier illisible : {e}")
        finally:
            cur.close()
        nmcl = self.nomenclature(f.nomenclature)
        resumes = [donnees.resume(l, i, nmcl, f) for i, l in enumerate(f.lignes)]
        annotations, orphelins = stockage.rattacher(f.lignes, stockage.lire(self.jsonl(f.cle)))
        with self.verrou:
            self.fichier, self.nmcl, self.resumes = f, nmcl, resumes
            self.annotations, self.orphelins = annotations, orphelins
        return self.ouverture()

    def ouverture(self) -> dict:
        f = self.fichier
        return {
            "fichier": {
                "cle": f.cle, "source": f.source, "run_id": f.run_id, "run_dir": f.run_dir, "run_info": f.run_info,
                "col_label": f.col_label, "col_city": f.col_city, "col_id": f.col_id, "tiers": list(f.tiers),
                "nomenclature": f.nomenclature, "entree": f.entree, "absentes": f.absentes,
                "avertissements": f.avertissements + ([self.nmcl.avertissement] if self.nmcl.avertissement else []),
                "orphelins": len(self.orphelins),
                "importe": Path(f.source).parent == self.dossier / "fichiers",
            },
            "lignes": self.resumes,
            "annotations": {str(i): a for i, a in self.annotations.items()},
        }

    def courant(self, cle) -> donnees.Fichier:
        if self.fichier is None or cle != self.fichier.cle:
            raise ErreurHttp(409, "ce fichier n'est plus celui qui est ouvert : recharger la page")
        return self.fichier

    def cible_export(self, annotateur: str) -> tuple[str, str]:
        """(dossier, chemin) de l'export pour cet annotateur."""
        f = self.fichier
        dossier = f"{f.run_dir}/annotations" if f.run_dir else f"{S3_DIR}/annotations/{f.cle}"
        return dossier, f"{dossier}/annotations_{stockage.nom_annotateur(annotateur)}.parquet"


# --------------------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------------------
def r_etat(etat: Etat, q, corps):
    proxy = os.getenv("VSCODE_PROXY_URI", "")
    return {"s3_ok": etat.s3_ok, "message_s3": etat.message_s3, "annotateur": etat.args.annotateur,
            "runs_dirs": etat.runs_dirs, "url": proxy.replace("{{port}}", str(etat.args.port)) if proxy else "",
            "courant": etat.ouverture() if etat.fichier else None}


def r_fichiers(etat: Etat, q, corps):
    if etat.cache_runs and time.monotonic() - etat.cache_runs[0] < 30 and not q.get("rafraichir"):
        return etat.cache_runs[1]
    runs, avertissements = [], []
    for d in etat.runs_dirs:
        if is_s3(d) and not etat.s3_ok:
            avertissements.append(f"{d} : {etat.message_s3}")
            continue
        cur = etat.curseur()
        try:
            runs += donnees.lister_runs(cur, d)
        except (duckdb.Error, KeyError) as e:
            avertissements.append(f"{d} : {message_s3(e) if is_s3(d) else e}")
        finally:
            cur.close()
    for r in runs:
        r["n_annotations"] = len(stockage.derniers(stockage.lire(etat.jsonl(donnees.cle_fichier(r["sortie"], r["run_id"]))))) if r["sortie"] else 0
    imports = []
    for p in sorted((etat.dossier / "fichiers").glob("*.parquet")):
        cle = p.stem
        if not cle.startswith("nmcl_") and not any(r["sortie"] and donnees.cle_fichier(r["sortie"], r["run_id"]) == cle for r in runs):
            imports.append({"chemin": str(p), "cle": cle, "n_annotations": len(stockage.derniers(stockage.lire(etat.jsonl(cle))))})
    out = {"runs": runs, "imports": imports, "avertissements": avertissements}
    etat.cache_runs = (time.monotonic(), out)
    return out


def r_ouvrir(etat: Etat, q, corps):
    chemin = str(corps.get("chemin") or "")
    copie = etat.dossier / "fichiers"
    p = Path(chemin)
    if not is_s3(chemin) and p.is_absolute() and p.parent == copie and p.exists():
        # fichier déjà copié ou importé : on le rouvre tel quel (sa clé est son nom)
        return etat.ouvrir(str(p), cle=p.stem, col_label=corps.get("col_label"), col_city=corps.get("col_city"))
    source = donnees.valider_chemin(chemin, etat.racines)
    if is_s3(source) and not etat.s3_ok:
        raise ErreurHttp(502, etat.message_s3)
    return etat.ouvrir(source, col_label=corps.get("col_label"), col_city=corps.get("col_city"))


def r_recharger(etat: Etat, q, corps):
    f = etat.courant(corps.get("cle"))
    if Path(f.source).parent == etat.dossier / "fichiers":
        raise ErreurHttp(400, "fichier importé depuis l'ordinateur : pas de source à recopier")
    return etat.ouvrir(f.source, cle=f.cle, col_label=f.col_label, col_city=f.col_city, recharger=True)


def r_ligne(etat: Etat, q, corps):
    f = etat.courant(q.get("cle"))
    i = int(q["i"]) if str(q.get("i", "")).isdigit() else -1
    if not 0 <= i < len(f.lignes):
        raise ErreurHttp(400, "ligne inexistante")
    d = donnees.detail(f, i, etat.nmcl)
    d["historique"] = [r for r in stockage.lire(etat.jsonl(f.cle)) if r["ligne"] == i][-20:]
    return d


def r_nomenclature(etat: Etat, q, corps):
    if etat.nmcl is None:
        raise ErreurHttp(409, "aucun fichier ouvert")
    return etat.nmcl.json()


def r_annoter(etat: Etat, q, corps):
    f = etat.courant(corps.get("cle"))
    i = corps.get("i")
    if not isinstance(i, int) or not 0 <= i < len(f.lignes):
        raise ErreurHttp(400, "ligne inexistante")
    try:
        rec = stockage.valider(f.lignes[i], i, corps, etat.nmcl.libelles)
    except stockage.ErreurAnnotation as e:
        raise ErreurHttp(400, str(e))
    with etat.verrou:
        if etat.fichier is not f:
            raise ErreurHttp(409, "le fichier a changé : recharger la page")
        dernier = etat.annotations.get(i)
        if stockage.plus_recent_refuse(dernier, rec):
            return {"annotation": dernier, "ignore": True}
        stockage.ajouter(etat.jsonl(f.cle), rec)
        etat.annotations[i] = {**rec, "perimee": False}
    return {"annotation": etat.annotations[i]}


def lire_export_distant(etat: Etat, chemin: str) -> list[dict] | None:
    cur = etat.curseur()
    try:
        dossier, nom = chemin.rsplit("/", 1)
        if not any(x.rsplit("/", 1)[-1] == nom for x in donnees.list_files(cur, f"{dossier}/*")):
            return None
        c = cur.execute("SELECT * FROM read_parquet(?)", [chemin])
        noms = [d[0] for d in c.description]
        return [dict(zip(noms, map(donnees.valeur_json, r))) for r in c.fetchall()]
    finally:
        cur.close()


def r_exporter(etat: Etat, q, corps):
    f = etat.courant(corps.get("cle"))
    annotateur = str(corps.get("annotateur") or "")
    try:
        dossier, chemin = etat.cible_export(annotateur)
    except stockage.ErreurAnnotation as e:
        raise ErreurHttp(400, str(e))
    if is_s3(chemin) and not etat.s3_ok:
        raise ErreurHttp(502, etat.message_s3)
    with etat.verrou:
        records = stockage.a_exporter(etat.annotations)
        perimees = sum(1 for a in etat.annotations.values() if a.get("verdict") and a["perimee"])
        a_completer = sum(1 for r in records if r["verdict"] == "faux" and not r["code_attendu"])
    try:
        distant = lire_export_distant(etat, chemin)
    except (duckdb.Error, KeyError) as e:
        raise ErreurHttp(502, message_s3(e))
    locales = {r["ligne"] for r in records}
    manquantes = sorted({r["ligne"] for r in distant or [] if isinstance(r.get("ligne"), int)} - locales)
    apercu = {"chemin": chemin, "n": len(records), "perimees": perimees, "orphelins": len(etat.orphelins),
              "a_completer": a_completer, "distant": None if distant is None else len(distant),
              "distantes_absentes": len(manquantes)}
    if not corps.get("confirme"):
        return apercu
    if manquantes and not corps.get("accepter_perte"):
        raise ErreurHttp(409, f"l'export existant contient {len(manquantes)} ligne(s) absentes d'ici : "
                              "les récupérer d'abord, ou confirmer leur perte", **apercu)
    if not records:
        raise ErreurHttp(400, "aucune annotation à exporter")
    cur = etat.curseur()
    try:
        if not is_s3(dossier):
            Path(dossier).mkdir(parents=True, exist_ok=True)
        stockage.ecrire_export(cur, f.copie, f.entree, f.colonnes, records, {"run_id": f.run_id, "source": f.source}, chemin)
        relu = cur.execute("SELECT count(*) FROM read_parquet(?)", [chemin]).fetchone()[0]
    except (duckdb.Error, KeyError) as e:
        raise ErreurHttp(502, message_s3(e) if is_s3(chemin) else f"export impossible : {e}")
    finally:
        cur.close()
    if relu != len(records):
        raise ErreurHttp(500, f"export relu avec {relu} lignes au lieu de {len(records)}")
    log(f"export : {relu} ligne(s) -> {chemin}")
    return {**apercu, "ecrit": relu}


def r_recuperer(etat: Etat, q, corps):
    f = etat.courant(corps.get("cle"))
    try:
        _, chemin = etat.cible_export(str(corps.get("annotateur") or ""))
        distant = lire_export_distant(etat, chemin)
    except stockage.ErreurAnnotation as e:
        raise ErreurHttp(400, str(e))
    except (duckdb.Error, KeyError) as e:
        raise ErreurHttp(502, message_s3(e))
    if distant is None:
        raise ErreurHttp(404, f"pas d'export à récupérer : {chemin}")
    recs = stockage.records_depuis_export(distant, f.lignes, f.col_label, f.col_city)
    with etat.verrou:
        ajoutes = [r for r in recs if r["ligne"] not in etat.annotations]
        for r in ajoutes:
            stockage.ajouter(etat.jsonl(f.cle), r)
        etat.annotations, etat.orphelins = stockage.rattacher(f.lignes, stockage.lire(etat.jsonl(f.cle)))
    return {"ajoutees": len(ajoutes), "ignorees": len(distant) - len(ajoutes), **etat.ouverture()}


def r_importer(etat: Etat, q, corps_brut: bytes):
    nom = Path(str(q.get("nom") or "fichier.parquet")).name
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", nom.removesuffix(".parquet"))[:80] or "fichier"
    if len(corps_brut) < 12 or corps_brut[:4] != b"PAR1" or corps_brut[-4:] != b"PAR1":
        raise ErreurHttp(400, "ce n'est pas un fichier Parquet")
    sha = hashlib.sha256(corps_brut).hexdigest()[:8]
    cle = f"import__{stem}__{sha}"
    dest = etat.dossier / "fichiers" / f"{cle}.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(corps_brut)
    cur = etat.curseur()
    try:
        cur.execute("SELECT * FROM read_parquet(?) LIMIT 0", [str(tmp)])
    except duckdb.Error:
        tmp.unlink(missing_ok=True)
        raise ErreurHttp(400, "fichier Parquet illisible")
    finally:
        cur.close()
    os.replace(tmp, dest)
    return etat.ouvrir(str(dest), cle=cle)


def r_telecharger(etat: Etat, q, corps):
    f = etat.courant(q.get("cle"))
    fmt = "csv" if q.get("format") == "csv" else "parquet"
    with etat.verrou:
        records = stockage.a_exporter(etat.annotations)
    if not records:
        raise ErreurHttp(400, "aucune annotation à télécharger")
    fd, tmp = tempfile.mkstemp(suffix="." + fmt)
    os.close(fd)
    cur = etat.curseur()
    try:
        stockage.ecrire_export(cur, f.copie, f.entree, f.colonnes, records, {"run_id": f.run_id, "source": f.source}, tmp, fmt)
        contenu = Path(tmp).read_bytes()
    finally:
        cur.close()
        os.unlink(tmp)
    if fmt == "csv":
        contenu = "﻿".encode() + contenu  # BOM : Excel lit l'UTF-8
    return ("fichier", f"annotations_{f.cle}.{fmt}", "text/csv; charset=utf-8" if fmt == "csv" else "application/octet-stream", contenu)


ROUTES_GET = {"api/etat": r_etat, "api/fichiers": r_fichiers, "api/ligne": r_ligne,
              "api/nomenclature": r_nomenclature, "api/telecharger": r_telecharger}
ROUTES_POST = {"api/ouvrir": r_ouvrir, "api/recharger": r_recharger, "api/annoter": r_annoter,
               "api/exporter": r_exporter, "api/recuperer": r_recuperer}


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------
def politique_securite(index_html: str) -> str:
    """CSP de la page : seuls nos fichiers, plus le petit script inline (autorisé par son empreinte)."""
    m = re.search(r"<script>(.*?)</script>", index_html, flags=re.S)
    empreinte = base64.b64encode(hashlib.sha256(m.group(1).encode()).digest()).decode() if m else ""
    return ("default-src 'none'; script-src 'self'" + (f" 'sha256-{empreinte}'" if empreinte else "")
            + "; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
              "form-action 'none'; frame-ancestors 'none'")


class Gestionnaire(BaseHTTPRequestHandler):
    etat: Etat = None
    csp: str = ""
    server_version = "annotation"
    sys_version = ""

    def log_message(self, format, *args):  # jamais les libellés ni les corps : méthode, route, statut
        pass

    def log_request(self, code="-", size="-"):
        if str(code) not in ("200", "304"):
            log(f"  {self.command} {urlsplit(self.path).path} -> {code}")

    def envoyer(self, statut: int, contenu: bytes, type_: str, entetes: dict | None = None):
        self.send_response(statut)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(contenu)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (entetes or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(contenu)

    def json(self, statut: int, obj):
        self.envoyer(statut, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8",
                     {"Cache-Control": "no-store"})

    def route(self) -> tuple[str, dict]:
        u = urlsplit(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        return u.path.lstrip("/"), q

    def traiter(self, fonction):
        try:
            fonction()
        except ErreurHttp as e:
            self.json(e.statut, {"erreur": e.message, **{k: v for k, v in e.extra.items() if v is not None}})
        except donnees.ErreurOuverture as e:
            self.json(e.statut, {"erreur": str(e), **({"colonnes": e.colonnes} if e.colonnes else {})})
        except stockage.ErreurAnnotation as e:
            self.json(400, {"erreur": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            self.json(500, {"erreur": f"erreur interne : {type(e).__name__}: {e}"})

    def do_GET(self):
        self.traiter(self._get)

    def do_HEAD(self):
        self.traiter(self._get)

    def do_POST(self):
        self.traiter(self._post)

    def _get(self):
        chemin, q = self.route()
        if chemin in FICHIERS_STATIQUES:
            nom, type_ = FICHIERS_STATIQUES[chemin]
            entetes = {"Cache-Control": "no-cache"}
            if nom == "index.html":
                entetes["Content-Security-Policy"] = self.csp
            return self.envoyer(200, (STATIC / nom).read_bytes(), type_ + "; charset=utf-8", entetes)
        if chemin not in ROUTES_GET:
            raise ErreurHttp(404, "adresse inconnue")
        res = ROUTES_GET[chemin](self.etat, q, None)
        if isinstance(res, tuple) and res[0] == "fichier":
            _, nom, type_, contenu = res
            return self.envoyer(200, contenu, type_, {"Content-Disposition": f'attachment; filename="{nom}"',
                                                      "Cache-Control": "no-store"})
        self.json(200, res)

    def lire_corps(self, limite: int) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > limite:
            raise ErreurHttp(413, f"envoi trop gros (plus de {limite >> 20} Mo)")
        return self.rfile.read(n) if n else b""

    def _post(self):
        chemin, q = self.route()
        if self.headers.get(ENTETE_REQUIS[0]) != ENTETE_REQUIS[1]:
            raise ErreurHttp(403, "requête refusée (en-tête manquant)")
        if chemin == "api/importer":
            return self.json(200, r_importer(self.etat, q, self.lire_corps(LIMITE_UPLOAD)))
        if chemin not in ROUTES_POST:
            raise ErreurHttp(404, "adresse inconnue")
        try:
            corps = json.loads(self.lire_corps(LIMITE_JSON) or b"{}")
            assert isinstance(corps, dict)
        except (ValueError, AssertionError):
            raise ErreurHttp(400, "corps JSON invalide")
        self.json(200, ROUTES_POST[chemin](self.etat, q, corps))


def main() -> int:
    ap = argparse.ArgumentParser(description="Application locale d'annotation manuelle d'un fichier codé par run.py.")
    ap.add_argument("fichier", nargs="?", help="fichier codé à ouvrir au démarrage (s3:// ou local, facultatif)")
    ap.add_argument("--port", type=int, default=5000, help="port local (défaut 5000)")
    ap.add_argument("--runs-dir", default=f"{S3_DIR}/runs", help="dossier des runs proposés à l'accueil (défaut : runs/ du S3)")
    ap.add_argument("--annotateur", default=os.getenv("GIT_USER_NAME") or getpass.getuser(),
                    help="nom de l'annotateur (défaut : GIT_USER_NAME, sinon l'utilisateur système)")
    ap.add_argument("--nomenclature", help="nomenclature si le run n'a pas de run.json (défaut : nmcl_magasins_exemples.csv du S3)")
    ap.add_argument("--dossier", default=str(DATA_DIR / "annotations"), help="dossier des annotations locales (défaut data/annotations)")
    args = ap.parse_args()

    etat = Etat(args)
    if not etat.s3_ok:
        log(f"ATTENTION : {etat.message_s3}")
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    Gestionnaire.etat, Gestionnaire.csp = etat, politique_securite(index)
    if args.fichier:
        try:
            r_ouvrir(etat, {}, {"chemin": args.fichier})
            log(f"Fichier ouvert : {args.fichier}")
        except ErreurHttp as e:
            log(f"Fichier non ouvert : {e.message}")
    try:
        serveur = ThreadingHTTPServer(("127.0.0.1", args.port), Gestionnaire)
    except OSError as e:
        log(f"Port {args.port} indisponible ({e.strerror}) : choisir un autre port avec --port")
        return 1
    serveur.daemon_threads = True
    proxy = os.getenv("VSCODE_PROXY_URI")
    log(f"Application d'annotation : http://127.0.0.1:{args.port}/")
    if proxy:
        log(f"  à ouvrir dans le navigateur : {proxy.replace('{{port}}', str(args.port))}")
    log(f"  annotations enregistrées dans {etat.dossier}/ ; Ctrl+C pour arrêter")
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        log("\nArrêt (toutes les annotations sont déjà enregistrées).")
    finally:
        serveur.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
