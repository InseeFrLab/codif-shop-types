"""
run_cache.py : sauvegarde des résultats LLM d'un run de run.py, pour reprendre un run interrompu.

DOSSIER D'UN RUN : <runs-dir>/<run_id>/ (sur le S3 par défaut, ou dans un dossier local)
    run.json              paramètres du run (entrée, options) et complete = true/false
    metrics.json          consommation du run (temps, tokens, appels), cumulée sur ses sessions
                          (run.py, build_metrics) ; réécrit à la fin de chaque session qui appelle le LLM
    cache/part-*.parquet  checkpoints : un fichier tous les CHECKPOINT_SIZE résultats LLM ; ensemble,
                          ils forment un Parquet partitionné (lecture : read_parquet('.../cache/*.parquet'))
    <nom>_coded.parquet   sortie finale (écrite par run.py)
CACHE LOCAL : data/cache/<run_id>.jsonl, une ligne par résultat, écrite dès qu'il arrive (le S3 ne
    reçoit que tous les CHECKPOINT_SIZE résultats).

Une ligne du cache = un couple (libellé, commune) classé avec succès par le LLM, au format
CACHE_COLUMNS (le même en JSONL et en Parquet). Les échecs ne sont pas gardés : ils sont retentés.
Une réponse dont une recherche web a échoué (clé "erreur" dans searches : écrite avant que run.py
n'abandonne ces couples, par exemple pendant une panne de Serper) est écartée au chargement, et
refaite à la reprise (degradee).
Tout ce que contient une ligne se retrouve dans la sortie (searches -> colonne trace_json) : quand le
run est complet, le cache fait doublon et run.py le supprime (delete_cache).
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

CHECKPOINT_SIZE = 100  # résultats LLM par fichier de checkpoint sur le S3

CACHE_COLUMNS = {
    "label": "VARCHAR", "city": "VARCHAR", "code": "VARCHAR", "confidence": "VARCHAR",
    "justification": "VARCHAR", "model": "VARCHAR", "provider": "VARCHAR", "tokens": "INTEGER",
    "searches": "VARCHAR",  # détail des recherches web, en JSON
    # Consommation (absente des caches écrits avant leur ajout : lue comme None)
    "calls": "INTEGER", "prompt_tokens": "INTEGER", "completion_tokens": "INTEGER",
    "duration_s": "DOUBLE", "inference_s": "DOUBLE", "search_s": "DOUBLE",
    # Version Langfuse du prompt et lien vers la trace du couple (absents des caches plus anciens)
    "prompt_version": "INTEGER", "trace_url": "VARCHAR",
}
CONSUMPTION_FIELDS = ("calls", "prompt_tokens", "completion_tokens", "duration_s", "inference_s", "search_s")
TRACE_FIELDS = ("prompt_version", "trace_url")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


RUN_ID = re.compile(r"^run_\d{8}_\d{4}_\d{2}(?:_[0-9a-f]{4})?$")  # nom d'un dossier de run


def new_run_id() -> str:
    """run_JJMMAAAA_HHMM_SS_xxxx : le suffixe aléatoire sépare deux runs lancés dans la même seconde."""
    return f"run_{datetime.now():%d%m%Y_%H%M_%S}_{secrets.token_hex(2)}"


def date_run(run_id: str) -> str | None:
    """run_04122026_1512_18_8d88 -> '2026-12-04 15:12:18' (triable) ; None si ce n'est pas un identifiant de run."""
    m = re.match(r"run_(\d{2})(\d{2})(\d{4})_(\d{2})(\d{2})_(\d{2})", run_id)
    return f"{m[3]}-{m[2]}-{m[1]} {m[4]}:{m[5]}:{m[6]}" if m else None


def is_s3(path: str) -> bool:
    return str(path).startswith("s3://")


def list_files(con, pattern: str) -> list[str]:
    """Fichiers qui correspondent à un motif avec joker (liste vide si aucun)."""
    return [r[0] for r in con.execute("SELECT file FROM glob(?)", [pattern]).fetchall()]


def exists(con, path: str) -> bool:
    # Sur le S3, glob() d'un chemin sans joker le renvoie même s'il n'existe pas : on liste le dossier.
    folder, name = path.rsplit("/", 1)
    return any(f.rsplit("/", 1)[-1] == name for f in list_files(con, f"{folder}/*"))


# --------------------------------------------------------------------------------------
# run.json
# --------------------------------------------------------------------------------------
def write_run_info(con, run_dir: str, info: dict) -> None:
    if not is_s3(run_dir):
        Path(run_dir).mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY (SELECT unnest(?)) TO '{run_dir}/run.json' (FORMAT json)", [info])


def read_run_info(con, run_dir: str) -> dict:
    path = f"{run_dir}/run.json"
    if not exists(con, path):
        raise SystemExit(f"Run introuvable : {path} n'existe pas (vérifier l'identifiant et --runs-dir).")
    cur = con.execute("SELECT * FROM read_json(?)", [path])
    return dict(zip([d[0] for d in cur.description], cur.fetchone()))


# --------------------------------------------------------------------------------------
# metrics.json (dictionnaire plat, écrit comme run.json)
# --------------------------------------------------------------------------------------
def write_metrics(con, run_dir: str, metrics: dict) -> str:
    path = f"{run_dir}/metrics.json"
    if not is_s3(run_dir):
        Path(run_dir).mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY (SELECT unnest(?)) TO '{path}' (FORMAT json)", [metrics])
    return path


def read_metrics(con, run_dir: str) -> dict | None:
    """metrics.json d'un run, ou None s'il n'existe pas (run sans appel LLM, ou antérieur au fichier)."""
    path = f"{run_dir}/metrics.json"
    if not exists(con, path):
        return None
    cur = con.execute("SELECT * FROM read_json(?)", [path])
    metrics = dict(zip([d[0] for d in cur.description], cur.fetchone()))
    # read_json reconnaît les dates ISO (started_at, ended_at) : on les garde en texte, comme à l'écriture
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in metrics.items()}


# --------------------------------------------------------------------------------------
# Lignes du cache
# --------------------------------------------------------------------------------------
def to_row(key: tuple[str, str], result: dict) -> dict:
    """Résultat de classify_with_llm (réussi) -> ligne du cache. Une commune vide reste "" (clé)."""
    return {
        "label": key[0], "city": key[1], "code": result["code"],
        "confidence": result.get("confidence") or "", "justification": str(result.get("justification") or ""),
        "model": result.get("model") or "", "provider": result.get("provider") or "",
        "tokens": int(result.get("tokens") or 0),
        "searches": json.dumps(result.get("searches") or [], ensure_ascii=False),
        **{k: result.get(k) for k in CONSUMPTION_FIELDS + TRACE_FIELDS},
    }


def from_row(row: dict) -> tuple[tuple[str, str], dict]:
    """Ligne du cache -> (clé, résultat au format de classify_with_llm)."""
    key = (row["label"] or "", row["city"] or "")
    return key, {
        "code": row["code"], "confidence": row["confidence"] or "", "justification": row["justification"] or "",
        "searches": json.loads(row["searches"] or "[]"), "tokens": row["tokens"] or 0,
        "model": row["model"] or "", "provider": row["provider"] or "", "error": None, "raw_answer": None,
        **{k: row.get(k) for k in CONSUMPTION_FIELDS + TRACE_FIELDS},  # None dans un cache plus ancien que ces champs
    }


def degradee(result: dict) -> bool:
    """Réponse faite alors qu'une recherche web avait échoué (clé "erreur") : à ne jamais réutiliser."""
    return any(isinstance(s, dict) and "erreur" in s for s in result.get("searches") or [])


def write_part(con, rows: list[dict], cache_dir: str) -> str:
    """Écrit un checkpoint Parquet (nom unique) et renvoie son chemin."""
    path = f"{cache_dir}/part-{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}.parquet"
    if not is_s3(cache_dir):
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
    columns = ", ".join(f'"{c}" {t}' for c, t in CACHE_COLUMNS.items())
    con.execute(f"CREATE OR REPLACE TEMP TABLE _part ({columns})")
    try:
        con.executemany(f"INSERT INTO _part VALUES ({', '.join('?' * len(CACHE_COLUMNS))})",
                        [[r.get(c) for c in CACHE_COLUMNS] for r in rows])  # get : lignes JSONL anciennes
        con.execute(f"COPY _part TO '{path}' (FORMAT parquet)")
    finally:
        con.execute("DROP TABLE IF EXISTS _part")
    return path


def read_local(path: Path) -> list[dict]:
    """Lignes du JSONL local ; une ligne illisible (coupée par un crash) est ignorée."""
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def load_cache(con, run_dir: str, local_path: Path) -> tuple[dict[tuple[str, str], dict], list[dict]]:
    """Cache d'un run : checkpoints du dossier du run + JSONL local.

    Renvoie ({clé: résultat}, lignes du JSONL local absentes des checkpoints, à exporter).
    Les réponses dégradées (degradee) sont écartées ligne par ligne, avant d'entrer dans le cache : une
    réponse saine écrite ensuite pour la même clé est gardée, et l'écartée n'est jamais réexportée.
    """
    parts = list_files(con, f"{run_dir}/cache/*.parquet")
    exported = []
    if parts:
        # SELECT * : les checkpoints anciens n'ont pas toutes les colonnes de CACHE_COLUMNS
        cur = con.execute("SELECT * FROM read_parquet(?, union_by_name = true)", [parts])
        names = [d[0] for d in cur.description]
        exported = [dict(zip(names, r)) for r in cur.fetchall()]
    cache: dict[tuple[str, str], dict] = {}
    ecartees = set()
    for row in exported:
        key, result = from_row(row)
        if degradee(result):
            ecartees.add(key)
            continue
        cache[key] = result
    not_exported = []
    for row in read_local(local_path):
        key, result = from_row(row)
        if degradee(result):
            ecartees.add(key)
        elif key not in cache:
            cache[key] = result
            not_exported.append(row)
    ecartees -= set(cache)  # une réponse saine a été écrite depuis
    if ecartees:
        log(f"  cache du run : {len(ecartees)} réponse(s) faite(s) malgré une recherche web en échec, écartée(s) : "
            "ces couples seront refaits")
    return cache, not_exported


def has_cache(con, run_dir: str, local_path: Path) -> bool:
    return local_path.exists() or bool(list_files(con, f"{run_dir}/cache/*.parquet"))


class RunCache:
    """Écrit chaque résultat dans le JSONL local, et un checkpoint Parquet tous les CHECKPOINT_SIZE.

    À n'utiliser que depuis un seul thread (la connexion DuckDB n'est pas partagée entre threads).
    """

    def __init__(self, con, run_dir: str, local_path: Path, buffer: list[dict] | None = None):
        self.con, self.cache_dir, self.local_path = con, f"{run_dir}/cache", local_path
        self.buffer = list(buffer or [])  # lignes pas encore exportées en Parquet
        self._file = None

    def add(self, key: tuple[str, str], result: dict) -> None:
        row = to_row(key, result)
        if self._file is None:
            self.local_path.parent.mkdir(parents=True, exist_ok=True)
            # Si un crash a coupé la dernière ligne, on repart sur une nouvelle ligne.
            needs_newline = self.local_path.exists() and self.local_path.stat().st_size > 0 \
                and not self.local_path.read_bytes().endswith(b"\n")
            self._file = open(self.local_path, "a", encoding="utf-8")
            if needs_newline:
                self._file.write("\n")
        self._file.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._file.flush()
        self.buffer.append(row)
        if len(self.buffer) >= CHECKPOINT_SIZE:
            self.flush()

    def flush(self) -> None:
        """Exporte le tampon en Parquet. En cas d'échec, le tampon est gardé pour le prochain essai."""
        if not self.buffer:
            return
        try:
            path = write_part(self.con, self.buffer, self.cache_dir)
        except Exception as e:  # S3 injoignable, jeton expiré… : les lignes restent dans le JSONL local
            log(f"  ATTENTION : checkpoint non écrit ({type(e).__name__}: {e}) ; nouvel essai au prochain")
            return
        log(f"  checkpoint : {len(self.buffer)} résultat(s) -> {path}")
        self.buffer = []

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def delete_cache(con, run_dir: str, run_id: str, local_path: Path) -> bool:
    """Supprime les checkpoints (S3 : CLI aws) puis le JSONL local. Renvoie False si rien n'a pu être supprimé."""
    cache_dir = f"{run_dir}/cache"
    if not run_id or not cache_dir.endswith(f"/{run_id}/cache"):  # garde-fou avant une suppression récursive
        raise ValueError(f"chemin de cache inattendu : {cache_dir!r}")
    if list_files(con, f"{cache_dir}/*.parquet"):
        if is_s3(cache_dir):
            command = ["aws", "s3", "rm", f"{cache_dir}/", "--recursive"]
            if os.getenv("AWS_ENDPOINT_URL"):
                command += ["--endpoint-url", os.environ["AWS_ENDPOINT_URL"]]
            try:
                subprocess.run(command, check=True, capture_output=True, text=True)
            except FileNotFoundError:
                log(f"  ATTENTION : commande aws introuvable, cache gardé ({cache_dir}/ et {local_path})")
                return False
            except subprocess.CalledProcessError as e:
                log(f"  ATTENTION : échec de la suppression de {cache_dir}/ ({e.stderr.strip()}) ; cache gardé")
                return False
        else:
            shutil.rmtree(cache_dir, ignore_errors=True)
    local_path.unlink(missing_ok=True)
    return True
