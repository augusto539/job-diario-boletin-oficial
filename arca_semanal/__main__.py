"""
Orquestador del job semanal (PLAN_job_semanal_ARCA.md §2):

  0. advisory lock 727004 (el flock contra el job diario lo pone systemd)
  1. ¿hay archivo nuevo?  ARCA: ETag/304 · Registro: CKAN last_modified
  2. descarga segura (.part, Content-Length, CRC)
  3. lectura en flujo  → TSV staging + CSV del job diario + .gz histórico
  4. controles de cordura  → si falla: "abortada", no se toca nada
  5. comparación y aplicación en SQL, en una transacción
  6. CSV del job diario (solo con ARCA_ACTUALIZAR_CSV_JOB_DIARIO=1) e histórico
  7. limpieza
  8. CUIT de las sociedades cargadas sin él (completar.py; ARCA_COMPLETAR_CUIT=0 lo apaga)
  9. mail de resumen

Ejemplos:
  python -m arca_semanal                                  # corrida normal (las dos fuentes)
  python -m arca_semanal --fuente afip
  python -m arca_semanal --zip-afip X.zip --zip-rn Y.zip  # con archivos locales (pruebas / historia)
  python -m arca_semanal --solo-parseo /tmp/salida --zip-afip X.zip   # sin base: solo genera los CSV

Código de salida: 0 si todo terminó ok / sin cambios / abortado por un
control (el mail lo avisa); 1 si hubo un error inesperado (además dispara el
OnFailure= de systemd).
"""

from __future__ import annotations

import argparse
import logging
import os
import resource
import shutil
import sys
import time
from datetime import date
from pathlib import Path

from . import base, completar, config, fuentes, historico, parseo, resumen

log = logging.getLogger("arca_semanal")

CSV_AFIP = "Padrón sociedades.csv"
CSV_RN = "CLAEsMendoza.csv"
MINIMO_ABSOLUTO = {"afip": 300_000, "registro_nacional": 30_000}


def _rss_pico_mb() -> int:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(r / 1024 / 1024) if sys.platform == "darwin" else int(r / 1024)


def _controles(fuente: str, st, filas: int, ant: base.CorridaAnterior | None) -> str | None:
    """Devuelve el motivo para abortar, o None si todo está en orden."""
    lim = config.CONTROLES[fuente]
    if getattr(st, "faltan_columnas", None):
        return f"faltan columnas en la cabecera: {st.faltan_columnas}"
    for nombre, valor in st.proporciones().items():
        minimo = lim[f"{nombre}_min"]
        if valor < minimo:
            return f"control {nombre}: {valor:.4%} < {minimo:.1%}"
    if filas < MINIMO_ABSOLUTO[fuente]:
        return f"solo {filas} sociedades en el archivo (mínimo {MINIMO_ABSOLUTO[fuente]})"
    if ant and ant.filas_validas:
        r = filas / ant.filas_validas
        if not lim["volumen_min"] <= r <= lim["volumen_max"]:
            return (f"volumen: {filas} sociedades vs {ant.filas_validas} la corrida anterior "
                    f"({r:.1%}, rango {lim['volumen_min']:.0%}-{lim['volumen_max']:.0%})")
    return None


def _en_nuestra_base(conn, cid: int) -> int:
    with conn.cursor() as cur:
        cur.execute("""SELECT count(*) FROM arca.cambios c
                       WHERE c.corrida_id = %s
                         AND EXISTS (SELECT 1 FROM public.sociedades s WHERE s.cuit = c.cuit::text)""", (cid,))
        n = cur.fetchone()[0]
    conn.commit()
    return n


def _instalar_csv(nuevo: Path, nombre: str) -> str:
    """Reemplazo atómico (os.replace en el mismo disco): el job diario ve el
    archivo viejo o el nuevo, nunca uno a medio escribir. El anterior queda
    como .prev para volver atrás a mano."""
    config.PADRONES_DIR.mkdir(parents=True, exist_ok=True)
    destino = config.PADRONES_DIR / nombre
    if destino.exists():
        shutil.copy2(destino, destino.with_name(nombre + ".prev"))
    os.replace(nuevo, destino)
    return f"instalado {nombre}"


def _archivar(gz: Path, prefijo: str, fecha: date) -> None:
    config.HISTORICO_DIR.mkdir(parents=True, exist_ok=True)
    os.replace(gz, config.HISTORICO_DIR / f"{prefijo}_{fecha:%Y%m%d}{''.join(gz.suffixes)}")


def procesar_fuente(conn, fuente: str, args) -> dict:
    t0 = time.time()
    trabajo = config.TRABAJO_DIR
    trabajo.mkdir(parents=True, exist_ok=True)
    zip_local = Path(args.zip_afip if fuente == "afip" else args.zip_rn) if (
        args.zip_afip if fuente == "afip" else args.zip_rn) else None

    ant = base.ultima_ok(conn, fuente)
    tipo = "linea_base" if ant is None else ("manual" if zip_local else "semanal")
    cid = base.crear_corrida(conn, fuente, tipo)
    inf = {"fuente": fuente, "tipo": tipo, "corrida": cid}
    log.info(f"── {fuente}: corrida {cid} ({tipo}) ──")

    corto = "afip" if fuente == "afip" else "rn"
    tsv = trabajo / f"stg_{corto}.tsv"
    tsv_act = trabajo / "stg_rn_actividades.tsv"
    csv_nuevo = trabajo / (CSV_AFIP if fuente == "afip" else CSV_RN)
    gz = trabajo / (f"afip_pj.tsv.gz" if fuente == "afip" else "rn_mza.csv.gz")
    descargado = None

    def cerrar(estado: str, motivo: str | None = None, **extra):
        inf.update(estado=estado, motivo=motivo, duracion_seg=time.time() - t0,
                   rss_pico_mb=_rss_pico_mb(), **extra)
        conn.rollback()
        base.actualizar_corrida(conn, cid, estado=estado, motivo=motivo,
                                duracion_seg=round(inf["duracion_seg"], 1), rss_pico_mb=inf["rss_pico_mb"])
        log.info(f"{fuente}: {estado}" + (f" — {motivo}" if motivo else ""))
        return inf

    try:
        # 1-2. ¿Hay archivo nuevo? + descarga
        if zip_local:
            d = fuentes.describir_archivo_local(zip_local)
        elif fuente == "afip":
            etag = None if (args.forzar or ant is None) else ant.etag
            descargado = trabajo / "afip.zip"
            d = fuentes.descargar(config.URL_AFIP, descargado, etag_anterior=etag)
            if not d.cambio:
                return cerrar("sin_cambios", "ARCA respondió 304: el archivo no cambió desde la última corrida")
        else:
            rec = fuentes.recurso_rn_vigente()
            if ant and not args.forzar and ant.url == rec["url"] and ant.etag == rec["version"]:
                return cerrar("sin_cambios", f"CKAN: '{rec['nombre']}' sin cambios desde {rec['last_modified']:%d/%m/%Y}")
            descargado = trabajo / "rn.zip"
            d = fuentes.descargar(rec["url"], descargado)
            d.etag, d.last_modified = rec["version"], rec["last_modified"]

        # 3. Lectura en flujo
        if fuente == "afip":
            st = parseo.procesar_afip(d.ruta, tsv, csv_nuevo, gz)
            filas, leidas = st.pj, st.lineas
        else:
            seguidos = base.cuits_rn_seguidos(conn)
            st = parseo.procesar_rn(d.ruta, seguidos, tsv, tsv_act, csv_nuevo, gz)
            filas, leidas = st.cuits_mza, st.filas
            del seguidos
        fecha = (args.fecha or st.fecha_archivo
                 or (d.last_modified.date() if d.last_modified else None) or date.today())
        inf.update(fecha_archivo=fecha, filas_validas=filas)
        base.actualizar_corrida(conn, cid, fecha_archivo=fecha, url=d.url, archivo=st.miembro,
                                etag=d.etag, last_modified=d.last_modified, bytes=d.bytes,
                                sha256=d.sha256, filas_leidas=leidas)
        log.info(f"{fuente}: {st.miembro} — {leidas:,} filas leídas, {filas:,} sociedades, "
                 f"RSS pico {_rss_pico_mb()} MB")

        # 4. Controles (antes de tocar nada)
        if ant and ant.fecha_archivo and fecha <= ant.fecha_archivo and not args.forzar:
            return cerrar("sin_cambios", f"el archivo ({fecha}) no es más nuevo que la última corrida OK "
                                         f"({ant.fecha_archivo})")
        motivo = _controles(fuente, st, filas, ant)
        if motivo:
            return cerrar("abortada", motivo)

        # 5. Comparación y aplicación (una transacción)
        desde = ant.fecha_archivo if ant else None
        tope = None if args.forzar else config.CONTROLES[fuente]["tope_cambios"]
        foto = base.tamanio_foto(conn, fuente)
        linea_base = tipo == "linea_base"
        try:
            if fuente == "afip":
                res = base.aplicar_afip(conn, cid, tsv, desde, fecha, linea_base, tope, foto)
            else:
                res = base.aplicar_rn(conn, cid, tsv, tsv_act, desde, fecha, linea_base, tope, foto)
        except base.TopeSuperado as e:
            return cerrar("abortada", f"tope de cambios: {e} (si es legítimo, correr con ARCA_FORZAR=1)")
        base.vacuum(conn, ("arca.padron_pj",) if fuente == "afip" else
                    ("arca.rn_sociedades", "arca.rn_actividades"))
        base.vacuum(conn, ("arca.cambios",))

        # 6. CSV del job diario + histórico
        if config.ACTUALIZAR_CSV_JOB_DIARIO and not args.no_instalar_csv:
            inf["csv_job_diario"] = _instalar_csv(csv_nuevo, csv_nuevo.name)
        else:
            inf["csv_job_diario"] = f"no instalado (ARCA_ACTUALIZAR_CSV_JOB_DIARIO apagado); candidato en {csv_nuevo}"
        _archivar(gz, "afip_pj" if fuente == "afip" else "rn_mza", fecha)

        inf.update(altas=res.altas, ausencias=res.ausencias, reapariciones=res.reapariciones,
                   cambios=res.cambios, detalle=res.detalle, filas_validas=res.filas_validas,
                   ventana=f"{desde} → {fecha}" if desde else None,
                   en_nuestra_base=None if linea_base else _en_nuestra_base(conn, cid))
        inf.update(estado="ok", duracion_seg=time.time() - t0, rss_pico_mb=_rss_pico_mb())
        base.actualizar_corrida(conn, cid, duracion_seg=round(inf["duracion_seg"], 1),
                                rss_pico_mb=inf["rss_pico_mb"])
        log.info(f"{fuente}: ok — {res.eventos} eventos {res.detalle or ''} "
                 f"en {inf['duracion_seg']:.1f} s, RSS pico {inf['rss_pico_mb']} MB")
        return inf
    except Exception as e:
        log.exception(f"{fuente}: error inesperado")
        try:
            return cerrar("error", f"{type(e).__name__}: {e}")
        except Exception:
            log.exception("Tampoco se pudo registrar el error en arca.corridas")
            inf.update(estado="error", motivo=str(e))
            return inf
    finally:
        # 7. Limpieza (el CSV candidato queda en trabajo/ si no se instaló)
        for f in (tsv, tsv_act, descargado):
            if f is not None:
                Path(f).unlink(missing_ok=True)
        gz.unlink(missing_ok=True)


def solo_parseo(args) -> int:
    """Sin base de datos: genera los CSV del job diario y las fotos, para comparar."""
    salida = Path(args.solo_parseo)
    salida.mkdir(parents=True, exist_ok=True)
    if args.zip_afip:
        st = parseo.procesar_afip(Path(args.zip_afip), salida / "stg_afip.tsv", salida / CSV_AFIP,
                                  salida / "afip_pj.tsv.gz")
        log.info(f"afip: {st}  {st.proporciones()}")
    if args.zip_rn:
        st = parseo.procesar_rn(Path(args.zip_rn), set(), salida / "stg_rn.tsv",
                                salida / "stg_rn_actividades.tsv", salida / CSV_RN, salida / "rn_mza.csv.gz")
        log.info(f"registro_nacional: {st}  {st.proporciones()}")
    log.info(f"RSS pico {_rss_pico_mb()} MB")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m arca_semanal", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fuente", choices=("afip", "registro_nacional", "todas"), default="todas")
    ap.add_argument("--zip-afip", help="usar este zip local de ARCA en vez de descargarlo")
    ap.add_argument("--zip-rn", help="usar este zip local del Registro Nacional en vez de descargarlo")
    ap.add_argument("--fecha", type=date.fromisoformat, help="fecha del archivo (si no se deduce del nombre)")
    ap.add_argument("--forzar", action="store_true", default=config.FORZAR,
                    help="ignora ETag/fecha y el tope de cambios (equivale a ARCA_FORZAR=1)")
    ap.add_argument("--sin-mail", action="store_true")
    ap.add_argument("--no-instalar-csv", action="store_true",
                    help="no reemplaza los CSV del job diario aunque el flag esté encendido")
    ap.add_argument("--no-completar-cuit", action="store_true",
                    help="no completa el CUIT de las sociedades cargadas sin él")
    ap.add_argument("--solo-parseo", metavar="DIR", help="no toca la base: solo genera CSV/TSV en DIR")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                        stream=sys.stdout)
    if args.solo_parseo:
        return solo_parseo(args)

    fuentes_a_correr = ("afip", "registro_nacional") if args.fuente == "todas" else (args.fuente,)
    conn = base.conectar()
    try:
        if not base.tomar_lock(conn):
            log.error("Otra corrida del job semanal tiene el advisory lock 727004; no se hace nada.")
            return 1
        try:
            informes = [procesar_fuente(conn, f, args) for f in fuentes_a_correr]
        finally:
            base.soltar_lock(conn)
    finally:
        conn.close()

    cuit = {"estado": "apagado"} if args.no_completar_cuit else completar.completar()

    try:
        extra = historico.sincronizar()
    except Exception:
        log.exception("Falló la copia del histórico al bucket (no afecta a la base)")
        extra = "Histórico en el bucket: error inesperado al subir (ver el log)"
    asunto, cuerpo = resumen.armar(informes, extra, cuit)
    log.info(f"{asunto}\n{cuerpo}")
    if not args.sin_mail:
        resumen.enviar(asunto, cuerpo)
    return 1 if any(i["estado"] == "error" for i in [*informes, cuit]) else 0


if __name__ == "__main__":
    sys.exit(main())
