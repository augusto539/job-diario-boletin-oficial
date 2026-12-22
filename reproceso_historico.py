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
    python reproceso_historico.py "ruta al enriquecido.csv" --complementar [--dry-run]

MODO --complementar (agregar lo que faltó, sin borrar nada)
    Para boletines que YA tienen actos cargados pero a los que les faltaron
    edictos (p. ej. el bug de extraer_bloques_seccion que cortaba la sección en
    "DISPOSICIONES TRANSITORIAS", corregido en diciembre de 2026). Busca el
    boletín por `id_pdf`, compara las filas de la re-extracción contra los
    actos que ya tiene (por sociedad: cada acto cargado "explica" una fila) y
    carga SOLO las filas que sobran. No borra actos ni vínculos, así que no
    pierde `notificaciones_enviadas` (ON DELETE CASCADE sobre actos) ni
    vínculos con baja en otro boletín, y no dispara avisos: el worker de
    notificaciones solo mira los boletines que le pasa el job diario.
    Es idempotente: una segunda corrida con el mismo archivo no agrega nada.
    Un boletín se SALTEA (con aviso) si no existe, si la fecha del archivo no
    coincide con la de la base, o si algún acto ya cargado no matchea con
    ninguna fila (p. ej. cambió el nombre normalizado): agregarle filas ahí
    podría duplicar sociedades. Con --dry-run se ejecutan las inserciones
    reales dentro de la transacción y se deshacen al final (ROLLBACK), así que
    los conteos son exactos y se validan las restricciones de la base.
    El archivo sale de `preparar_reproceso.py` (extracción + enriquecido).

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
    resolver_sociedad, resolver_persona, resolver_socio_juridico, completar_persona,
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


def _sociedades_con_actos_en(cur, bid: int) -> set:
    cur.execute("SELECT DISTINCT sociedad_id FROM actos WHERE boletin_id = %s", (bid,))
    return {sid for sid, in cur.fetchall()}


def _sin_ningun_acto(cur, ids: set) -> list:
    """De `ids`, las sociedades que ya no tienen actos en ningún boletín."""
    cur.execute(
        "SELECT s.id FROM sociedades s WHERE s.id = ANY(%s) "
        "AND NOT EXISTS (SELECT 1 FROM actos a WHERE a.sociedad_id = s.id) ORDER BY s.id",
        (sorted(ids),),
    )
    return [sid for sid, in cur.fetchall()]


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
        d = ci._construir_sociedad_nueva(filas_soc)
        sid = resolver_sociedad(cur, cuit_candidato, nkey, sociedad_cache, tipo=d["tipo"])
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
            profs = split_multi(r.get("Profesiones de los socios"), n)
            fnacs = split_multi(r.get("Fechas de nacimiento de los socios"), n)
            doms = split_multi(r.get("Domicilios particulares de los socios"), n)
            emails = split_multi(r.get("Domicilio electrónico de los socios"), n)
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
                completar_persona(cur, pid, profs[i], fnacs[i], doms[i], emails[i],
                                  provincia_id, caches["dep"], caches["loc"])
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


def _leer_tabla(path: Path) -> pd.DataFrame:
    """CSV (el `enriquecido.csv` del job diario / de preparar_reproceso.py) o Excel."""
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path)  # igual que cargar_incremental.cargar()
    return pd.read_excel(path)


def _armar_contexto(cur):
    """Catálogos, provincia y caches que comparten todos los modos."""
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
    return lookups, provincia_id, caches


# ── Modo --complementar ──────────────────────────────────────────────────────

def _buscar_boletin_por_id_pdf(cur, idp):
    """(id, fecha) del boletín con ese id_pdf (UNIQUE), o None."""
    cur.execute("SELECT id, fecha FROM boletines WHERE id_pdf = %s", (str(idp),))
    return cur.fetchone()


def _clave_sociedad(r) -> str:
    """Misma clave con la que _reprocesar_boletin agrupa las filas por sociedad."""
    return texto(r.get("Nombre normalizado")) or ci.norm_key(r.get("Nombre de la sociedad")) or "(sin nombre)"


def _cuit_candidato(filas_soc: list):
    """Primer CUIT utilizable entre las filas de una sociedad (igual que _reprocesar_boletin)."""
    for r in filas_soc:
        c = clean_cuit(r.get("CUIT de la sociedad")) or clean_cuit(r.get("CUIT empresa"))
        if c:
            return c
    return None


def _filtrar_ya_cargadas(cur, bid: int, filas: list, sociedad_cache: dict):
    """
    Separa las filas de la re-extracción de un boletín en las que ya están
    cargadas y las que faltan. Cada acto ya cargado de una sociedad "explica"
    UNA fila de esa sociedad (se descuenta de un cupo); lo que sobra es nuevo.
    Solo lee (resolver_sociedad es un SELECT).

    Devuelve (filas_nuevas, cantidad_omitidas, actos_sin_explicar). Si
    actos_sin_explicar > 0, hay actos cargados que ninguna fila reconoce
    (otro nombre, otro CUIT): el caller no debe agregar nada en ese boletín.
    """
    cur.execute("SELECT sociedad_id, count(*) FROM actos WHERE boletin_id = %s GROUP BY sociedad_id", (bid,))
    cupo = {sid: n for sid, n in cur.fetchall()}

    por_clave: dict = {}
    for r in filas:
        por_clave.setdefault(_clave_sociedad(r), []).append(r)
    sid_por_clave = {
        clave: resolver_sociedad(
            cur, _cuit_candidato(filas_soc), clave, sociedad_cache,
            tipo=ci._construir_sociedad_nueva(filas_soc)["tipo"],
        )
        for clave, filas_soc in por_clave.items()
    }

    nuevas, omitidas = [], 0
    for r in filas:  # en el orden original del archivo
        sid = sid_por_clave[_clave_sociedad(r)]
        if sid is not None and cupo.get(sid, 0) > 0:
            cupo[sid] -= 1
            omitidas += 1
        else:
            nuevas.append(r)
    return nuevas, omitidas, sum(cupo.values())


def _complementar_boletines(cur, grupos, dry_run, lookups, provincia_id, caches):
    prefijo = "[dry-run] " if dry_run else ""
    resumen = {
        "boletines_complementados": 0, "sin_cambios": 0, "saltados": 0,
        "filas_ya_cargadas": 0, "actos_agregados": 0, "vinculos_agregados": 0,
    }
    saltados_detalle = []

    for g in grupos:
        fecha, idp = g["fecha"], g["idp"]
        if not idp or fecha is None:
            resumen["saltados"] += 1
            saltados_detalle.append(f"sin id_pdf o sin fecha (idp={idp}, fecha={fecha})")
            continue

        fila = _buscar_boletin_por_id_pdf(cur, idp)
        if fila is None:
            resumen["saltados"] += 1
            saltados_detalle.append(f"{fecha} (idp={idp}): el boletín no existe en la base")
            continue
        bid, fecha_bd = fila
        if fecha_bd != fecha:
            resumen["saltados"] += 1
            saltados_detalle.append(f"idp={idp}: la fecha del archivo ({fecha}) no coincide con la de la base ({fecha_bd})")
            continue

        actos_antes, vinculos_antes = _contar_a_reemplazar(cur, bid)
        nuevas, omitidas, sin_explicar = _filtrar_ya_cargadas(cur, bid, g["filas"], caches["sociedad"])

        if sin_explicar:
            resumen["saltados"] += 1
            saltados_detalle.append(
                f"{fecha} (idp={idp}): {sin_explicar} de los {actos_antes} actos ya cargados no matchean con "
                f"ninguna fila del archivo; se saltea para no duplicar sociedades"
            )
            continue
        if not nuevas:
            resumen["sin_cambios"] += 1
            log.info(f"{prefijo}{fecha} (idp={idp}, bid={bid}): ya tiene los {actos_antes} actos, nada para agregar.")
            continue

        _reprocesar_boletin(cur, bid, idp, fecha, nuevas, lookups, provincia_id, caches)
        actos_despues, vinculos_despues = _contar_a_reemplazar(cur, bid)
        if actos_despues - actos_antes != len(nuevas):
            # No debería pasar (un acto por fila); si pasa, el ROLLBACK general lo deshace.
            raise RuntimeError(
                f"idp={idp}: se esperaban {len(nuevas)} actos nuevos y quedaron {actos_despues - actos_antes}"
            )
        log.info(
            f"{prefijo}{fecha} (idp={idp}, bid={bid}): {omitidas} de {len(g['filas'])} filas ya estaban; "
            f"se agregan {len(nuevas)} actos (actos {actos_antes}->{actos_despues}, "
            f"vínculos {vinculos_antes}->{vinculos_despues})."
        )
        resumen["boletines_complementados"] += 1
        resumen["filas_ya_cargadas"] += omitidas
        resumen["actos_agregados"] += len(nuevas)
        resumen["vinculos_agregados"] += vinculos_despues - vinculos_antes

    return resumen, saltados_detalle


def complementar(excel_path: Path, dry_run: bool, conn=None) -> dict:
    """Modo --complementar (ver el docstring del módulo). Solo agrega, nunca borra."""
    df = _leer_tabla(excel_path)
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
        ci.verificar_esquema(cur)
        lookups, provincia_id, caches = _armar_contexto(cur)
        grupos = ci._agrupar_por_boletin(df)

        resumen, saltados_detalle = _complementar_boletines(cur, grupos, dry_run, lookups, provincia_id, caches)
        log.info(f"Resumen: {resumen}")
        for detalle in saltados_detalle:
            log.warning(f"Saltado: {detalle}")

        if dry_run:
            conn.rollback()
            log.info("--dry-run: las inserciones se ejecutaron dentro de la transacción y se deshicieron (ROLLBACK); no quedó nada escrito.")
        else:
            conn.commit()
            log.info("Cambios confirmados (COMMIT).")
        return resumen
    except Exception:
        conn.rollback()
        log.exception("Complemento falló -- ROLLBACK completo, no se aplicó nada.")
        raise
    finally:
        conn.rollback()
        cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()
        if conn_propia:
            conn.close()


def reprocesar(excel_path: Path, dry_run: bool, conn=None) -> dict:
    df = _leer_tabla(excel_path)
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
        ci.verificar_esquema(cur)
        lookups, provincia_id, caches = _armar_contexto(cur)

        grupos = ci._agrupar_por_boletin(df)
        procesados_reemplazo = procesados_relleno = saltados = gemelos_borrados = 0
        actos_total = vinculos_total = actos_nuevos_total = 0
        saltados_detalle = []
        sociedades_reemplazadas: set = set()  # las que tenían actos en los boletines borrados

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
                    sociedades_reemplazadas |= _sociedades_con_actos_en(cur, bid)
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

        # Borrar actos no borra sociedades: si la re-extracción escribe un nombre
        # de una forma que no se reconoce, la sociedad vieja queda vacía.
        sin_actos = _sin_ningun_acto(cur, sociedades_reemplazadas) if sociedades_reemplazadas else []
        if sin_actos:
            log.warning(
                f"{len(sin_actos)} sociedad(es) quedan sin ningún acto después del reemplazo "
                f"(revisar si se crearon de nuevo con otro nombre): {sin_actos}"
            )

        resumen = {
            "sociedades_sin_actos": len(sin_actos),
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
    parser.add_argument("excel", type=Path, help="Ruta al Excel (o .csv enriquecido) de re-extracción")
    parser.add_argument("--dry-run", action="store_true", help="Calcula y muestra qué haría, sin dejar nada escrito")
    parser.add_argument(
        "--complementar", action="store_true",
        help="Boletines que YA tienen actos pero les faltaron edictos: busca por id_pdf y agrega SOLO las filas que "
             "faltan, sin borrar nada (ver el docstring del módulo)",
    )
    args = parser.parse_args()

    if not args.excel.exists():
        log.error(f"No existe: {args.excel}")
        sys.exit(1)

    if args.complementar:
        complementar(args.excel, dry_run=args.dry_run)
    else:
        reprocesar(args.excel, dry_run=args.dry_run)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    main()
