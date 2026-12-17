"""Copy the SIMAT tables (structure + rows) from the real SIMAT to the local copy.

The source is read-only (connect_mysql); the target is the compose service `simat`.
Run with `make simat-local`.
"""

import sys

from app.integrations.simat.escritura import TABLAS_SIMAT, connect_escritura, es_destino_local

LOTE = 500


def copiar(origen, destino) -> dict[str, int]:
    resumen = {}
    with destino.cursor() as dst:
        # The real data carries zero dates and the like: load it as it is.
        dst.execute("SET SESSION sql_mode = ''")
        for tabla in TABLAS_SIMAT:
            with origen.cursor() as src:
                src.execute(f"SHOW CREATE TABLE `{tabla}`")
                ddl = list(src.fetchone().values())[1]
                src.execute(f"SELECT * FROM `{tabla}`")  # noqa: S608 constant names
                filas = src.fetchall()
            dst.execute(f"DROP TABLE IF EXISTS `{tabla}`")
            dst.execute(ddl)
            if filas:
                cols = list(filas[0])
                sql = (
                    f"INSERT INTO `{tabla}` ({', '.join(f'`{c}`' for c in cols)}) "  # noqa: S608 table/column names come from the source
                    f"VALUES ({', '.join(['%s'] * len(cols))})"
                )
                for i in range(0, len(filas), LOTE):
                    dst.executemany(sql, [[f[c] for c in cols] for f in filas[i : i + LOTE]])
            resumen[tabla] = len(filas)
    destino.commit()
    return resumen


def main() -> None:
    from app.integrations.simat.extract import connect_mysql

    if not es_destino_local():
        print(
            "SIMAT_ESCRITURA_HOST no es la copia local (simat, localhost o 127.0.0.1) o coincide "
            "con el SIMAT real: se rechaza para no borrar tablas ajenas."
        )
        sys.exit(1)
    origen = connect_mysql()
    destino = connect_escritura()
    try:
        resumen = copiar(origen, destino)
    finally:
        origen.close()
        destino.close()
    print("Copia local del SIMAT lista:")
    for tabla, n in resumen.items():
        print(f"  {tabla}: {n} filas")


if __name__ == "__main__":
    main()
