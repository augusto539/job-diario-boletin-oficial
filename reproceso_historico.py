"""
reproceso_historico.py — aplica una re-extracción más profunda (escribano,
registro notarial, mejor detalle de socios/actos) a boletines que YA están
cargados en la base con la extracción original, de antes de que el pipeline
capturara esos campos (se reconocen porque `boletines.id_pdf IS NULL`, dato
que tampoco existía cuando se cargaron).

A diferencia de `cargar_incremental.py` (que asume que cada boletín es
nuevo), acá el boletín YA EXISTE: se lo busca por fecha, se le completa el
id_pdf, y se le BORRAN Y RECREAN los actos/vínculos con los datos nuevos del
Excel. `sociedades` nunca se toca directamente — se sigue resolviendo/
completando vía `resolver_sociedad`/`_upgrade_sociedad`, igual que en la
carga diaria — así que cualquier socio jurídico ya promovido a mano desde el
panel de admin (036/037_socios_juridicos.sql) se re-vincula solo al recrear
los vínculos: `resolver_socio_juridico()` resuelve por CUIT/nombre contra lo
que ya exista, sin tratamiento especial de nuestra parte.

Uso:
    python reproceso_historico.py "ruta al excel.xlsx" [--dry-run]

Conexión: mismas variables que el resto del repo (DATABASE_URL o
PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD).
"""

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cargar_incremental as ci
from transformaciones import (
    conectar, Lookup, get_or_create_provincia_mendoza,
    resolver_sociedad, resolver_persona, resolver_socio_juridico,
    texto, truncar, split_multi, clean_cuit, parse_fecha, parse_pct, parece_empresa,
)

log = logging.getLogger("reproceso_historico")

# Advisory lock propio -- 727_001 es del job diario (cargar_incremental.py),
# 727_002 es del worker de notificaciones del backend web (notificaciones.ts).
LOCK_KEY = 727_003


def _buscar_boletin_pendiente(cur, fecha):
    cur.execute("SELECT id FROM boletines WHERE fecha = %s AND id_pdf IS NULL", (fecha,))
    row = cur.fetchone()
    return row[0] if row else None


def _buscar_boletin_huerfano(cur, idp):
    """
    Boletín "cáscara": ya tiene id_pdf (de un backfill anterior, ver hallazgo
    en producción) pero CERO actos -- nunca se cargó contenido. A diferencia
    de _buscar_boletin_pendiente (que matchea por fecha porque el id_pdf
    todavía no existe), acá matcheamos directo por id_pdf: ya es la clave
    exacta, sin ambigüedad de fecha posible.
    """
    if not idp:
        return None
    cur.execute(
        "SELECT b.id FROM boletines b WHERE b.id_pdf = %s "
        "AND NOT EXISTS (SELECT 1 FROM actos a WHERE a.boletin_id = b.id)",
        (idp,),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _buscar_huerfano_gemelo(cur, idp, bid_actual):
    """
    Caso encontrado en producción: una fecha "pendiente" (id_pdf NULL, con
    actos viejos) puede tener una fila HERMANA que ya tiene id_pdf=idp pero
    cero actos (ver _buscar_boletin_huerfano) -- ambas describen el MISMO
    boletín real. Como id_pdf es UNIQUE, antes de hacer UPDATE ... SET
    id_pdf en la fila pendiente hay que borrar esta gemela vacía, si existe.
    """
    if not idp:
        return None
    cur.execute(
        "SELECT b.id FROM boletines b WHERE b.id_pdf = %s AND b.id <> %s "
        "AND NOT EXISTS (SELECT 1 FROM actos a WHERE a.boletin_id = b.id)",
        (idp, bid_actual),
    )
    row = cur.fetchone()
    return row[0] if row else None


def _contar_a_reemplazar(cur, bid: int) -> tuple[int, int]:
    cur.execute("SELECT count(*) FROM actos WHERE boletin_id = %s", (bid,))
    actos = cur.fetchone()[0]
    cur.execute(
        "SELECT count(*) FROM vinculos WHERE acto_alta_id IN (SELECT id FROM actos WHERE boletin_id=%s) "
        "   OR acto_baja_id IN (SELECT id FROM actos WHERE boletin_id=%s)",
        (bid, bid),
    )
    vinculos = cur.fetchone()[0]
    return actos, vinculos


def _borrar_actos_existentes(cur, bid: int) -> None:
    # vinculos.acto_alta_id/acto_baja_id -> actos es ON DELETE NO ACTION (no
    # CASCADE): hay que borrar los vínculos antes que los actos.
    cur.execute(
        "DELETE FROM vinculos WHERE acto_alta_id IN (SELECT id FROM actos WHERE boletin_id = %s) "
        "   OR acto_baja_id IN (SELECT id FROM actos WHERE boletin_id = %s)",
        (bid, bid),
    )
    cur.execute("DELETE FROM actos WHERE boletin_id = %s", (bid,))


def _reprocesar_boletin(cur, bid, idp, fecha, filas, lookups, provincia_id, caches):
    """
    Igual a `cargar_incremental.procesar_boletin()`, salvo que el boletín YA
    existe (bid resuelto por el caller, sin INSERT INTO boletines) -- ver ese
    archivo para la lógica de sociedades/actos/vínculos, copiada acá tal cual
    salvo por ese primer paso.
    """
    cur.execute("UPDATE boletines SET id_pdf = %s WHERE id = %s", (truncar(idp, 40) if idp else None, bid))

    por_nombre: dict = {}
    orden_nombres: list = []
    for r in filas:
        nkey = texto(r.get("Nombre normalizado")) or ci.norm_key(r.get("Nombre de la sociedad")) or "(sin nombre)"
        if nkey not in por_nombre:
            por_nombre[nkey] = []
            orden_nombres.append(nkey)
        por_nombre[nkey].append(r)

    sid_por_nombre = {}
    sociedad_cache = caches["sociedad"]
    for nkey in orden_nombres:
        filas_soc = por_nombre[nkey]
        cuit_candidato = None
        for r in filas_soc:
            cuit_candidato = clean_cuit(r.get("CUIT de la sociedad")) or clean_cuit(r.get("CUIT empresa"))
            if cuit_candidato:
                break
        sid = resolver_sociedad(cur, cuit_candidato, nkey, sociedad_cache)
        d = ci._construir_sociedad_nueva(filas_soc)
        if sid is None:
            sid = ci._crear_sociedad(cur, d, nkey, lookups, provincia_id, caches)
            sociedad_cache[nkey] = sid
            cuit_nueva = clean_cuit(d["cuit_ext"]) or clean_cuit(d["cuit_reg"])
            if cuit_nueva:
                sociedad_cache[cuit_nueva] = sid
        else:
            ci._upgrade_sociedad(cur, sid, d, lookups, provincia_id, caches)
        sid_por_nombre[nkey] = sid

    persona_cache = caches["persona"]

    for r in filas:
        nkey = texto(r.get("Nombre normalizado")) or ci.norm_key(r.get("Nombre de la sociedad")) or "(sin nombre)"
        sid = sid_por_nombre[nkey]

        fecha_acto = parse_fecha(r.get("Fecha del acto"))
        fecha_pub = parse_fecha(r.get("Fecha publicación en boletín"))

        escribano_id = None
        if not ci.es_vacio(r.get("Escribano interviniente")):
            escribano_id = resolver_persona(cur, r.get("Escribano interviniente"), None, None, persona_cache)

        cur.execute(
            "INSERT INTO actos "
            "(sociedad_id, tipo_acto_id, fecha_acto, fecha_publicacion, boletin_id, "
            " descripcion, escribano_id, registro_notarial) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (
                sid,
                lookups["tipo_acto"].get(r.get("Tipo de acto")) or lookups["tipo_acto"].get("Otro"),
                fecha_acto, fecha_pub, bid,
                texto(r.get("Descripción del acto")),
                escribano_id,
                truncar(texto(r.get("Registro notarial")), 120),
            ),
        )
        aid = cur.fetchone()[0]

        nombres = split_multi(r.get("Nombres de los socios"))
        n = len(nombres)
        if n:
            dnis = split_multi(r.get("DNI de los socios"), n)
            cuits = split_multi(r.get("CUIT/CUIL de los socios"), n)
            cargos = split_multi(r.get("Cargos de los socios"), n)
            pcts = split_multi(r.get("Porcentaje de los socios"), n)
            for i in range(n):
                if ci.es_vacio(nombres[i]) and ci.es_vacio(dnis[i]) and ci.es_vacio(cuits[i]):
                    continue
                if parece_empresa(nombres[i]):
                    miembro_sid, cuit_fb, nom_fb = resolver_socio_juridico(cur, nombres[i], cuits[i], sociedad_cache)
                    pct = parse_pct(pcts[i])
                    ci._crear_vinculo(cur, sid, lookups["rol"].get("Socio"), fecha_acto, aid,
                                       soc_miembro=miembro_sid, cuit_jur=cuit_fb if miembro_sid is None else None,
                                       nombre_jur=nom_fb if miembro_sid is None else None, porcentaje=pct)
                    continue
                pid = resolver_persona(cur, nombres[i], dnis[i], cuits[i], persona_cache)
                if pid is None:
                    continue
                pct = parse_pct(pcts[i])
                roles_txt = [c.strip() for c in str(cargos[i]).split("/") if c.strip()] if not ci.es_vacio(cargos[i]) else []
                if not roles_txt:
                    roles_txt = ["Socio"]
                primero = True
                for rt in roles_txt:
                    rol_id = lookups["rol"].get(rt)
                    ci._crear_vinculo(cur, sid, rol_id, fecha_acto, aid, persona_id=pid,
                                       porcentaje=pct if primero else None)
                    primero = False

        jnoms = split_multi(r.get("Nombres de los socios jurídicos"))
        if jnoms:
            jm = len(jnoms)
            jcuits = split_multi(r.get("CUIT de los socios jurídicos"), jm)
            jpcts = split_multi(r.get("Porcentaje de los socios jurídicos"), jm)
            rol_socio = lookups["rol"].get("Socio")
            for i in range(jm):
                if ci.es_vacio(jnoms[i]):
                    continue
                miembro_sid, cuit_fb, nom_fb = resolver_socio_juridico(cur, jnoms[i], jcuits[i], sociedad_cache)
                pct = parse_pct(jpcts[i])
                ci._crear_vinculo(cur, sid, rol_socio, fecha_acto, aid,
                                   soc_miembro=miembro_sid, cuit_jur=cuit_fb if miembro_sid is None else None,
                                   nombre_jur=nom_fb if miembro_sid is None else None, porcentaje=pct)

        anoms = split_multi(r.get("Nombres de los apoderados"))
        if anoms:
            am = len(anoms)
            adnis = split_multi(r.get("DNI de los apoderados"), am)
            rol_apo = lookups["rol"].get("Apoderado")
            for i in range(am):
                if ci.es_vacio(anoms[i]):
                    continue
                pid = resolver_persona(cur, anoms[i], adnis[i], None, persona_cache)
                if pid is not None:
                    ci._crear_vinculo(cur, sid, rol_apo, fecha_acto, aid, persona_id=pid)

    return bid


def reprocesar(excel_path: Path, dry_run: bool, conn=None) -> dict:
    df = pd.read_excel(excel_path)
    log.info(f"Leyendo {excel_path.name}: {len(df)} filas.")

    conn_propia = conn is None
    if conn is None:
        conn = conectar()
    conn.autocommit = False
    cur = conn.cursor()

    cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
    if not cur.fetchone()[0]:
        raise RuntimeError("No se pudo tomar el advisory lock -- ¿hay otra corrida en curso?")

    try:
        lookups = {
            "tipo_soc": Lookup(cur, "tipos_sociedad"),
            "tipo_acto": Lookup(cur, "tipos_acto"),
            "rol": Lookup(cur, "roles"),
            "ganancias": Lookup(cur, "estados_ganancias"),
            "iva": Lookup(cur, "estados_iva"),
            "match": Lookup(cur, "tipos_match_arca"),
            "desc_clae": ci._cargar_desc_clae(),
        }
        cur.execute("SELECT codigo FROM grupos_clae")
        lookups["grupos_validos"] = {r[0] for r in cur.fetchall()}
        provincia_id = get_or_create_provincia_mendoza(cur)

        caches = {"dep": {}, "loc": {}, "sociedad": {}, "persona": {}}

        grupos = ci._agrupar_por_boletin(df)
        procesados_reemplazo = procesados_relleno = saltados = gemelos_borrados = 0
        actos_total = vinculos_total = actos_nuevos_total = 0
        saltados_detalle = []

        for g in grupos:
            fecha, idp = g["fecha"], g["idp"]
            if fecha is None:
                saltados += 1
                saltados_detalle.append(f"sin fecha (idp={idp})")
                continue

            bid = _buscar_boletin_pendiente(cur, fecha)
            modo = "reemplazo"
            if bid is None:
                bid = _buscar_boletin_huerfano(cur, idp)
                modo = "relleno"
            if bid is None:
                saltados += 1
                saltados_detalle.append(f"{fecha} (idp={idp}): sin boletín pendiente ni huérfano para esa fecha/id")
                continue

            actos_n, vinculos_n = _contar_a_reemplazar(cur, bid)  # 0/0 en modo "relleno", esperado

            gemelo_id = _buscar_huerfano_gemelo(cur, idp, bid) if modo == "reemplazo" else None
            if gemelo_id:
                gemelos_borrados += 1

            if dry_run:
                verbo = "reemplazaría" if modo == "reemplazo" else "completaría (relleno, sin borrar nada)"
                extra = f" [borraría también huérfana gemela id={gemelo_id}]" if gemelo_id else ""
                log.info(
                    f"[dry-run] {fecha} (idp={idp}, bid={bid}, modo={modo}): {verbo} "
                    f"{actos_n} actos / {vinculos_n} vínculos por {len(g['filas'])} filas nuevas.{extra}"
                )
            else:
                if modo == "reemplazo":
                    if gemelo_id:
                        cur.execute("DELETE FROM boletines WHERE id = %s", (gemelo_id,))
                    _borrar_actos_existentes(cur, bid)
                _reprocesar_boletin(cur, bid, idp, fecha, g["filas"], lookups, provincia_id, caches)
                log.info(
                    f"{fecha} (idp={idp}, bid={bid}, modo={modo}): "
                    f"{actos_n} actos / {vinculos_n} vínculos reemplazados, {len(g['filas'])} filas nuevas cargadas."
                )

            if modo == "reemplazo":
                procesados_reemplazo += 1
            else:
                procesados_relleno += 1
            actos_total += actos_n
            vinculos_total += vinculos_n
            actos_nuevos_total += len(g["filas"])

        resumen = {
            "procesados_reemplazo": procesados_reemplazo,
            "procesados_relleno": procesados_relleno,
            "saltados": saltados,
            "gemelos_huerfanos_borrados": gemelos_borrados,
            "actos_reemplazados": actos_total,
            "vinculos_reemplazados": vinculos_total,
            "actos_nuevos_totales": actos_nuevos_total,
        }
        log.info(f"Resumen: {resumen}")
        if saltados_detalle:
            log.info(f"Saltados sin match ({len(saltados_detalle)}), primeros 10: {saltados_detalle[:10]}")

        if dry_run:
            conn.rollback()
            log.info("--dry-run: no se escribió nada (ROLLBACK).")
        else:
            conn.commit()
            log.info("Cambios confirmados (COMMIT).")

        return resumen
    except Exception:
        conn.rollback()
        log.exception("Reproceso falló -- ROLLBACK completo, no se aplicó nada.")
        raise
    finally:
        # Cubre el caso de excepción antes de llegar al commit/rollback de
        # arriba, dejando la transacción abortada -- ver mismo comentario en
        # cargar_incremental.cargar().
        conn.rollback()
        cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()
        if conn_propia:
            conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("excel", type=Path, help="Ruta al Excel de re-extracción")
    parser.add_argument("--dry-run", action="store_true", help="Calcula y muestra qué haría, sin escribir nada")
    args = parser.parse_args()

    if not args.excel.exists():
        log.error(f"No existe: {args.excel}")
        sys.exit(1)

    reprocesar(args.excel, dry_run=args.dry_run)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    main()
