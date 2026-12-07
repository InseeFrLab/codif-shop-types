"""
verifier_export.py : relit un export d'annotations (Parquet, s3:// ou local) avec DuckDB.

Lecture seule : affiche le nombre de lignes, la répartition des verdicts et les premières lignes.

    uv run -m annotation.verifier_export s3://projet-budget-famille/data/shop-types-classification/runs/<run_id>/annotations/annotations_<annotateur>.parquet
    uv run -m annotation.verifier_export data/annotations/export.parquet --lignes 10
"""

import argparse

import duckdb

from common.run_cache import is_s3


def main() -> None:
    ap = argparse.ArgumentParser(description="Relit un export d'annotations avec DuckDB (lecture seule).")
    ap.add_argument("fichier", help="chemin du Parquet exporté (s3:// ou local)")
    ap.add_argument("--lignes", type=int, default=5, help="nombre de lignes à afficher (défaut : 5)")
    args = ap.parse_args()

    if is_s3(args.fichier):
        from common.s3 import connect  # secret S3 construit depuis les variables AWS_*
        con = connect()
    else:
        con = duckdb.connect()

    n, debut, fin = con.execute(
        "SELECT count(*), min(horodatage), max(horodatage) FROM read_parquet(?)", [args.fichier]
    ).fetchone()
    print(f"{args.fichier}\n{n} ligne(s), annotées du {debut} au {fin}\n")

    print("Verdicts :")
    for verdict, nb in con.execute(
        "SELECT verdict, count(*) FROM read_parquet(?) GROUP BY verdict ORDER BY verdict", [args.fichier]
    ).fetchall():
        print(f"  {verdict} : {nb}")

    c = con.execute(
        "SELECT ligne, MAG_DEP, COM_DEP, code, verdict, code_attendu FROM read_parquet(?) ORDER BY ligne LIMIT ?",
        [args.fichier, args.lignes],
    )
    print(f"\n{args.lignes} premières lignes :")
    print(" | ".join(d[0] for d in c.description))
    for r in c.fetchall():
        print(" | ".join("" if v is None else str(v) for v in r))


if __name__ == "__main__":
    main()
