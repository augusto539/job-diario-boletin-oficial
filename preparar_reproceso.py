"""
preparar_reproceso.py — arma el archivo que consume
`reproceso_historico.py --complementar` para boletines puntuales que ya están
cargados pero a los que les faltaron edictos (ver ese módulo).

Hace lo mismo que el job diario hasta antes de cargar: descarga los PDFs
oficiales de los ids indicados, extrae las sociedades con Claude y las
enriquece con los padrones ARCA. NO escribe actos ni vínculos en la base (lo
único que escribe en la base es la fila de gasto de API en
`gasto_extraccion_ia`, igual que el job diario). El resultado queda en
`<salida>/enriquecido.csv`.

Uso (en producción, dentro del contenedor del job, ver deploy/README.md):

    python preparar_reproceso.py 32513 32540 32572 --sin-extraer   # gratis
    python preparar_reproceso.py 32513 32540 32572                 # gasta API
    python reproceso_historico.py <salida>/enriquecido.csv --complementar --dry-run

  --sin-extraer   solo valida los ids contra la base, descarga los PDFs y
                  cuenta cuántos edictos (bloques) tiene cada boletín contra
                  cuántos actos ya tiene cargados, con la cantidad estimada de
                  llamadas a Claude. No usa la API. Conviene correrlo primero.
  --salida DIR    carpeta de trabajo (default: $BOLETIN_DATA_DIR/reproceso/<fecha-hora>)

Los PDFs se bajan a una carpeta propia dentro de <salida>, no a la de los
boletines pendientes del job diario, así que no interfiere con él.
"""

import argparse
import json
import logging
import math
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

JOB_DIR = Path(__file__).resolve().parent
DEP_DIR = JOB_DIR / "dependencias_externas"
sys.path.insert(0, str(JOB_DIR))
sys.path.insert(0, str(DEP_DIR))

import run_diario as rd  # reusa _enriquecer y _registrar_gasto_ia tal cual los usa el job diario
from transformaciones import conectar

log = logging.getLogger("preparar_reproceso")

# Lo que loguea extraer_sociedades.py cuando una llamada a Claude falla y la
# da por "sin sociedades" (devuelve lista vacía y el PDF igual queda marcado
# como procesado). Cada llamada agrupa BLOQUES_POR_LLAMADA edictos, así que
# una sola falla pierde 2 en silencio. Acá no se puede dejar pasar.
_MARCAS_FALLO_API = (
    "Error no recuperable", "Rate limit agotado", "Error de conexión agotado",
    "sin JSON válido", "Error 400",
)


def _validar_ids_en_la_base(ids: list[int]) -> dict:
    """{id_pdf: (fecha, actos_cargados)}. Corta si algún id no existe: no tiene
    sentido gastar API en un boletín que --complementar después va a saltear."""
    conn = conectar()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT b.id_pdf, b.fecha, count(a.id) FROM boletines b "
            "LEFT JOIN actos a ON a.boletin_id = b.id "
            "WHERE b.id_pdf = ANY(%s) GROUP BY b.id_pdf, b.fecha",
            ([str(i) for i in ids],),
        )
        en_base = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
    finally:
        conn.close()
    faltan = [i for i in ids if str(i) not in en_base]
    if faltan:
        raise SystemExit(f"Estos ids no existen en boletines.id_pdf (no se hace nada): {faltan}")
    return en_base


def _descargar(ids: list[int], carpeta_pdfs: Path) -> dict:
    """Baja cada id con la misma 'Descargar boletines.py' del job diario (mismo
    nombre de archivo, mismas validaciones) y devuelve {id: nombre_archivo}."""
    env = os.environ.copy()
    env["BOLETIN_DOWNLOAD_DIR"] = str(carpeta_pdfs)
    for i in ids:
        r = subprocess.run(
            [sys.executable, str(DEP_DIR / "Descargar boletines.py"), "--desde", str(i), "--hasta", str(i)],
            cwd=JOB_DIR, env=env, capture_output=True, text=True,
        )
        if r.returncode != 0:
            raise RuntimeError(f"No se pudo descargar {i}: {(r.stderr or r.stdout)[-1500:]}")
    mapping = json.loads((carpeta_pdfs / "ids_boletines.json").read_text(encoding="utf-8"))
    por_id = {int(v): k for k, v in mapping.items()}
    faltan = [i for i in ids if i not in por_id or not (carpeta_pdfs / por_id[i]).exists()]
    if faltan:
        raise RuntimeError(f"No quedó el PDF de estos ids (¿sin PDF en el sitio?): {faltan}")
    return {i: por_id[i] for i in ids}


def _contar_bloques(ids: list[int], archivos: dict, carpeta_pdfs: Path, en_base: dict) -> None:
    import extraer_sociedades as ex  # recién acá: arma logging; no necesita la API key
    log.info("Edictos por boletín (lectura del PDF, sin API):")
    total_bloques = total_llamadas = 0
    for i in ids:
        bloques = ex.extraer_bloques_seccion(str(carpeta_pdfs / archivos[i]))
        n = sum(1 for b in bloques if len(ex.limpiar_texto(ex.limpiar_encabezados(b))) >= 50)
        llamadas = math.ceil(n / ex.BLOQUES_POR_LLAMADA)
        fecha, actos = en_base[str(i)]
        log.info(f"  {i} ({fecha}): {n} edictos en el PDF, {actos} actos ya cargados -> faltarían ~{max(n - actos, 0)}")
        total_bloques += n
        total_llamadas += llamadas
    log.info(f"Total: {total_bloques} edictos, ~{total_llamadas} llamadas a Claude para extraerlos todos.")


def _extraer_y_enriquecer(carpeta_pdfs: Path, salida: Path) -> tuple[Path | None, list[str]]:
    """Devuelve (enriquecido.csv o None, líneas de error de la API)."""
    xlsx = salida / "extraido_tmp.xlsx"
    checkpoint = salida / "checkpoint.json"
    # Extracción siempre desde cero: un checkpoint viejo (p. ej. de una corrida
    # que falló) haría que extraer_sociedades.py saltee PDFs "ya procesados".
    for viejo in (xlsx, checkpoint):
        if viejo.exists():
            viejo.unlink()
    env = os.environ.copy()
    env["BOLETIN_INPUT_DIR"] = str(carpeta_pdfs)
    env["BOLETIN_OUTPUT_FILE"] = str(xlsx)
    env["BOLETIN_CHECKPOINT"] = str(checkpoint)
    env["BOLETIN_STATS_FILE"] = str(salida / "stats_ia.json")
    # Dónde busca extraer_sociedades.py el mapeo nombre->id (columna "ID del boletín").
    env["BOLETIN_DOWNLOAD_DIR"] = str(carpeta_pdfs)
    log.info(f"Extrayendo con Claude (usa la API) desde {carpeta_pdfs} ...")
    r = subprocess.run([sys.executable, str(DEP_DIR / "extraer_sociedades.py")],
                       cwd=JOB_DIR, env=env, capture_output=True, text=True)
    if r.stdout:
        log.info(r.stdout[-2000:])
    if r.returncode != 0:
        log.error(r.stderr[-3000:] if r.stderr else "(sin stderr)")
        raise RuntimeError(f"'extraer_sociedades.py' salió con código {r.returncode}")

    sin_color = re.sub(r"\x1b\[[0-9;]*m", "", r.stderr or "")  # extraer_sociedades.py colorea los errores
    fallos = [l.strip() for l in sin_color.splitlines() if any(m in l for m in _MARCAS_FALLO_API)]
    if not xlsx.exists():
        # Puede ser un boletín sin sección o una falla de la API.
        log.warning("No se extrajo ninguna sociedad. Si esperabas edictos, revisá los errores de la API.")
        return None, fallos

    extraido = salida / "extraido.csv"
    pd.read_excel(xlsx).to_csv(extraido, index=False)
    xlsx.unlink()
    rd._registrar_gasto_ia(salida)  # tarjeta "Gasto API" del panel de admin
    return rd._enriquecer(extraido, salida), fallos


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("ids", nargs="+", type=int, help="id_pdf de los boletines a re-extraer (ej. 32513 32540)")
    p.add_argument("--sin-extraer", action="store_true", help="solo descarga y cuenta edictos; no usa la API")
    p.add_argument("--salida", type=Path, help="carpeta de trabajo (default: $BOLETIN_DATA_DIR/reproceso/<fecha-hora>)")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    ids = sorted(set(args.ids))
    en_base = _validar_ids_en_la_base(ids)  # antes de crear nada en disco
    salida = args.salida or (rd.DATA_DIR / "reproceso" / datetime.now().strftime("%Y%m%d-%H%M"))
    carpeta_pdfs = salida / "pdfs"
    carpeta_pdfs.mkdir(parents=True, exist_ok=True)
    log.info(f"Carpeta de trabajo: {salida}")

    archivos = _descargar(ids, carpeta_pdfs)
    log.info(f"PDFs listos: {len(archivos)}")

    if args.sin_extraer:
        _contar_bloques(ids, archivos, carpeta_pdfs, en_base)
        log.info("--sin-extraer: no se usó la API. Para extraer, repetí sin esa opción (con la misma --salida para no volver a bajar).")
        return

    enriquecido, fallos = _extraer_y_enriquecer(carpeta_pdfs, salida)
    if enriquecido is not None:
        df = pd.read_csv(enriquecido)
        por_boletin = df.groupby(df["ID del boletín"].astype(str).str.replace(r"\.0$", "", regex=True)).size()
        for i in ids:
            fecha, actos = en_base[str(i)]
            log.info(f"  {i} ({fecha}): {int(por_boletin.get(str(i), 0))} filas extraídas, {actos} actos ya cargados")
        log.info(f"Archivo: {enriquecido}")
        log.info(f"Siguiente paso: python reproceso_historico.py {enriquecido} --complementar --dry-run")
    if fallos:
        log.error(
            f"{len(fallos)} error(es) de la API durante la extracción: el resultado es PARCIAL (cada llamada caída "
            "pierde 2 edictos). Repetí el comando con la misma --salida para completarlo: --complementar es "
            "idempotente y solo agrega lo que falta. Primeros errores:"
        )
        for linea in fallos[:5]:
            log.error(f"  {linea[:300]}")
        sys.exit(2)
    if enriquecido is None:
        sys.exit(1)


if __name__ == "__main__":
    main()
