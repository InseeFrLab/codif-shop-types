"""
Tire un échantillon aléatoire reproductible d'un fichier de magasins à coder, et l'enregistre
en Parquet sur le S3.

    uv run -m sampling.draw_sample                      # 100 lignes, graine 42
    uv run -m sampling.draw_sample --size 500 --seed 7 --input s3://.../real-inputs/<fichier>.parquet

Sortie : s3://.../samples/<nom du fichier d'entrée>_n<taille>_seed<graine>_<JJMMAAAA>.parquet

Reproductible : chaque ligne est classée par md5(graine + numéro de ligne dans le fichier), on
garde les premières. Même fichier et même graine => même échantillon, quelle que soit la machine.
Pour une même graine, l'échantillon de 100 est inclus dans celui de 200.

Les identifiants S3 sont lus dans les variables AWS_* du SSP Cloud.
"""

import argparse
from datetime import date
from pathlib import PurePosixPath

from common.s3 import S3_DIR, connect

SOURCE = f"{S3_DIR}/real-inputs/table_magasins_a_codif.parquet"


def main() -> None:
    ap = argparse.ArgumentParser(description="Tirage aléatoire reproductible des magasins à coder.")
    ap.add_argument("--size", type=int, default=100, help="nombre de lignes tirées (défaut 100)")
    ap.add_argument("--seed", type=int, default=42, help="graine du tirage (défaut 42)")
    ap.add_argument("--input", default=SOURCE, help=f"fichier Parquet à échantillonner (défaut : {SOURCE})")
    ap.add_argument("--output", help="fichier de sortie (défaut : dossier samples/ du S3)")
    args = ap.parse_args()

    nom = PurePosixPath(args.input).stem
    output = args.output or f"{S3_DIR}/samples/{nom}_n{args.size}_seed{args.seed}_{date.today():%d%m%Y}.parquet"
    con = connect()
    con.execute(
        f"""
        COPY (
            SELECT * EXCLUDE (file_row_number) FROM read_parquet(?, file_row_number = true)
            ORDER BY md5(CAST(? AS VARCHAR) || '-' || CAST(file_row_number AS VARCHAR))
            LIMIT ?
        ) TO '{output}' (FORMAT parquet)
        """,
        [args.input, args.seed, args.size],
    )
    n = con.execute(f"SELECT count(*) FROM read_parquet('{output}')").fetchone()[0]
    print(f"{n} lignes écrites dans {output}")


if __name__ == "__main__":
    main()
