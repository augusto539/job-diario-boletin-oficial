"""
Todo lo que toca Postgres: corridas, COPY a staging, comparación y
aplicación. El trabajo pesado lo hace la base, por conjuntos y contra claves
primarias (medido: <1 s para 535 mil filas en Postgres local).

La comparación y la aplicación de cada fuente van en UNA transacción: o entra
todo (diario de cambios + foto actual + corrida "ok") o no entra nada.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import psycopg2
import psycopg2.extras

from . import config

log = logging.getLogger("arca_semanal.base")


def conectar():
    """Mismas variables que el job diario (DATABASE_URL o PG*), sin importar
    transformaciones.py (que importa pandas)."""
    url = os.environ.get("DATABASE_URL")
    if url:
        conn = psycopg2.connect(url, application_name="job_semanal_arca")
    else:
        conn = psycopg2.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=os.environ.get("PGDATABASE", "boletin_sociedades"),
            user=os.environ.get("PGUSER", "boletin_admin"),
            password=os.environ.get("PGPASSWORD", "boletin_dev_password"),
            application_name="job_semanal_arca",
        )
    return conn


def tomar_lock(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (config.LOCK_KEY,))
        ok = cur.fetchone()[0]
    conn.commit()
    return ok


def soltar_lock(conn) -> None:
    try:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (config.LOCK_KEY,))
        conn.commit()
    except Exception:
        log.exception("No se pudo soltar el advisory lock (se libera igual al cerrar la conexión).")


# ── Corridas ─────────────────────────────────────────────────────────────────

@dataclass
class CorridaAnterior:
    id: int
    fecha_archivo: date | None
    etag: str | None
    url: str | None
    filas_validas: int | None


def ultima_ok(conn, fuente: str) -> CorridaAnterior | None:
    """La última corrida que dejó la foto actual en su estado (ok)."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, fecha_archivo, etag, url, filas_validas FROM arca.corridas
               WHERE fuente = %s AND estado = 'ok' AND tipo <> 'historica'
               ORDER BY id DESC LIMIT 1""",
            (fuente,),
        )
        fila = cur.fetchone()
    conn.commit()
    return CorridaAnterior(*fila) if fila else None


def crear_corrida(conn, fuente: str, tipo: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO arca.corridas (fuente, tipo, estado) VALUES (%s, %s, 'en_curso') RETURNING id",
            (fuente, tipo),
        )
        cid = cur.fetchone()[0]
    conn.commit()
    return cid


_COLUMNAS_CORRIDA = {
    "tipo", "estado", "terminada_en", "fecha_archivo", "url", "archivo", "etag", "last_modified",
    "bytes", "sha256", "filas_leidas", "filas_validas", "altas", "ausencias", "reapariciones",
    "cambios", "motivo", "duracion_seg", "rss_pico_mb",
}


def actualizar_corrida(conn_o_cur, cid: int, **campos) -> None:
    """Con una conexión: commitea solo. Con un cursor: queda en la transacción en curso."""
    campos = {k: v for k, v in campos.items() if k in _COLUMNAS_CORRIDA}
    if not campos:
        return
    sets = ", ".join(f"{k} = %({k})s" for k in campos)
    if "estado" in campos and campos["estado"] != "en_curso" and "terminada_en" not in campos:
        sets += ", terminada_en = now()"
    sql = f"UPDATE arca.corridas SET {sets} WHERE id = %(_id)s"
    if hasattr(conn_o_cur, "cursor"):
        with conn_o_cur.cursor() as cur:
            cur.execute(sql, {**campos, "_id": cid})
        conn_o_cur.commit()
    else:
        conn_o_cur.execute(sql, {**campos, "_id": cid})


def cuits_rn_seguidos(conn) -> set[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT cuit FROM arca.rn_sociedades")
        s = {r[0] for r in cur}
    conn.commit()
    return s


def tamanio_foto(conn, fuente: str) -> int:
    tabla = "arca.padron_pj" if fuente == "afip" else "arca.rn_sociedades"
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {tabla} WHERE presente")
        n = cur.fetchone()[0]
    conn.commit()
    return n


# ── Transacción de aplicación ────────────────────────────────────────────────

def _preparar_sesion(cur) -> None:
    cur.execute("SET LOCAL work_mem = %s", (config.SQL_WORK_MEM,))
    cur.execute("SET LOCAL lock_timeout = %s", (config.SQL_LOCK_TIMEOUT,))
    cur.execute("SET LOCAL statement_timeout = %s", (config.SQL_STATEMENT_TIMEOUT,))


def _copy(cur, tabla: str, tsv: Path, columnas: tuple[str, ...]) -> None:
    with open(tsv, encoding="utf-8") as f:
        cur.copy_expert(f"COPY {tabla} ({', '.join(columnas)}) FROM STDIN", f, size=64 * 1024)


def _contar(cur, sql: str, params: dict) -> int:
    cur.execute(sql, params)
    return cur.rowcount


@dataclass
class Resultado:
    altas: int = 0
    ausencias: int = 0
    reapariciones: int = 0
    cambios: int = 0
    filas_validas: int = 0
    detalle: dict | None = None

    @property
    def eventos(self) -> int:
        return self.altas + self.ausencias + self.reapariciones + self.cambios


class TopeSuperado(Exception):
    pass


# ── ARCA ─────────────────────────────────────────────────────────────────────

_AFIP_CAMPOS = ("ganancias", "iva", "empleador")


def aplicar_afip(conn, cid: int, tsv: Path, desde: date | None, hasta: date,
                 linea_base: bool, tope: float | None, foto_actual: int) -> Resultado:
    """
    Carga la foto nueva a staging y la compara contra arca.padron_pj. Si
    linea_base: solo carga la foto, sin eventos. Si los eventos superan el
    tope (fracción de foto_actual), levanta TopeSuperado ANTES del commit
    (rollback: no queda nada).
    """
    res = Resultado(detalle={})
    p = {"c": cid, "d": desde, "h": hasta}
    with conn.cursor() as cur:
        _preparar_sesion(cur)
        cur.execute("TRUNCATE arca.stg_padron_pj")
        _copy(cur, "arca.stg_padron_pj", tsv, ("cuit", "ganancias", "iva", "empleador"))
        cur.execute("""
            CREATE TEMP TABLE n ON COMMIT DROP AS
            SELECT DISTINCT ON (cuit) cuit, coalesce(ganancias, '') AS ganancias,
                   coalesce(iva, '') AS iva, coalesce(empleador, '') AS empleador
            FROM arca.stg_padron_pj WHERE cuit IS NOT NULL ORDER BY cuit""")
        res.filas_validas = cur.rowcount
        cur.execute("ALTER TABLE n ADD PRIMARY KEY (cuit)")
        cur.execute("ANALYZE n")

        if not linea_base:
            res.altas = _contar(cur, """
                INSERT INTO arca.cambios (corrida_id, fuente, cuit, campo, valor_nuevo, ventana_desde, ventana_hasta)
                SELECT %(c)s, 'afip', n.cuit, 'alta', concat_ws('/', n.ganancias, n.iva, n.empleador), %(d)s, %(h)s
                FROM n LEFT JOIN arca.padron_pj p USING (cuit) WHERE p.cuit IS NULL""", p)
            res.reapariciones = _contar(cur, """
                INSERT INTO arca.cambios (corrida_id, fuente, cuit, campo, valor_anterior, valor_nuevo, ventana_desde, ventana_hasta)
                SELECT %(c)s, 'afip', p.cuit, 'reaparicion', p.ausente_desde::text,
                       concat_ws('/', n.ganancias, n.iva, n.empleador), %(d)s, %(h)s
                FROM arca.padron_pj p JOIN n USING (cuit) WHERE NOT p.presente""", p)
            res.ausencias = _contar(cur, """
                INSERT INTO arca.cambios (corrida_id, fuente, cuit, campo, valor_anterior, ventana_desde, ventana_hasta)
                SELECT %(c)s, 'afip', p.cuit, 'ausencia', concat_ws('/', p.ganancias, p.iva, p.empleador), %(d)s, %(h)s
                FROM arca.padron_pj p WHERE p.presente AND NOT EXISTS (SELECT 1 FROM n WHERE n.cuit = p.cuit)""", p)
            cur.execute("""
                INSERT INTO arca.cambios (corrida_id, fuente, cuit, campo, valor_anterior, valor_nuevo, ventana_desde, ventana_hasta)
                SELECT %(c)s, 'afip', p.cuit, v.campo, v.antes, v.despues, %(d)s, %(h)s
                FROM arca.padron_pj p JOIN n USING (cuit)
                CROSS JOIN LATERAL (VALUES ('ganancias', p.ganancias, n.ganancias),
                                           ('iva',       p.iva,       n.iva),
                                           ('empleador', p.empleador, n.empleador)) v(campo, antes, despues)
                WHERE v.antes IS DISTINCT FROM v.despues
                RETURNING campo""", p)
            for (campo,) in cur.fetchall():
                res.detalle[campo] = res.detalle.get(campo, 0) + 1
            res.cambios = sum(res.detalle.values())

            if tope is not None and foto_actual and res.eventos > tope * foto_actual:
                raise TopeSuperado(
                    f"{res.eventos} eventos sobre {foto_actual} ({res.eventos / foto_actual:.1%}) "
                    f"superan el tope de {tope:.0%}"
                )

        # Foto actual: cambios + reapariciones, altas, ausencias.
        cur.execute("""
            UPDATE arca.padron_pj p SET ganancias = n.ganancias, iva = n.iva, empleador = n.empleador,
                   presente = true, ausente_desde = NULL, actualizado_en = %(h)s
            FROM n WHERE p.cuit = n.cuit
              AND (NOT p.presente OR (p.ganancias, p.iva, p.empleador) IS DISTINCT FROM (n.ganancias, n.iva, n.empleador))""", p)
        cur.execute("""
            INSERT INTO arca.padron_pj (cuit, ganancias, iva, empleador, presente, visto_desde, actualizado_en)
            SELECT n.cuit, n.ganancias, n.iva, n.empleador, true, %(h)s, %(h)s
            FROM n LEFT JOIN arca.padron_pj p USING (cuit) WHERE p.cuit IS NULL""", p)
        cur.execute("""
            UPDATE arca.padron_pj p SET presente = false, ausente_desde = %(h)s, actualizado_en = %(h)s
            WHERE p.presente AND NOT EXISTS (SELECT 1 FROM n WHERE n.cuit = p.cuit)""", p)
        cur.execute("TRUNCATE arca.stg_padron_pj")
        actualizar_corrida(cur, cid, estado="ok", filas_validas=res.filas_validas, altas=res.altas,
                           ausencias=res.ausencias, reapariciones=res.reapariciones, cambios=res.cambios)
    conn.commit()
    return res


# ── Registro Nacional ────────────────────────────────────────────────────────

# Campos que generan un evento cuando cambian. razon_social_norm es derivado;
# fecha_actualizacion_rn cambia con cualquier trámite (sería ruido): ambos se
# actualizan en la foto sin evento.
_RN_CAMPOS_EVENTO = (
    "razon_social", "tipo_societario",
    "dom_fiscal_provincia", "dom_fiscal_localidad", "dom_fiscal_estado",
    "dom_legal_provincia", "dom_legal_localidad",
)
_RN_COLUMNAS = (
    "cuit", "razon_social", "razon_social_norm", "tipo_societario", "fecha_contrato_social",
    "dom_fiscal_provincia", "dom_fiscal_localidad", "dom_fiscal_estado",
    "dom_legal_provincia", "dom_legal_localidad", "fecha_actualizacion_rn", "en_mendoza",
)


def aplicar_rn(conn, cid: int, tsv_soc: Path, tsv_act: Path, desde: date | None, hasta: date,
               linea_base: bool, tope: float | None, foto_actual: int) -> Resultado:
    res = Resultado(detalle={})
    p = {"c": cid, "d": desde, "h": hasta}
    cols = ", ".join(_RN_COLUMNAS)
    cols_n = ", ".join(f"n.{c}" for c in _RN_COLUMNAS)
    with conn.cursor() as cur:
        _preparar_sesion(cur)
        cur.execute("TRUNCATE arca.stg_rn_sociedades, arca.stg_rn_actividades")
        _copy(cur, "arca.stg_rn_sociedades", tsv_soc, _RN_COLUMNAS)
        _copy(cur, "arca.stg_rn_actividades", tsv_act,
              ("cuit", "actividad_codigo", "orden", "estado", "vigencia"))
        cur.execute(f"""
            CREATE TEMP TABLE n ON COMMIT DROP AS
            SELECT DISTINCT ON (cuit) {cols} FROM arca.stg_rn_sociedades
            WHERE cuit IS NOT NULL ORDER BY cuit""")
        cur.execute("ALTER TABLE n ADD PRIMARY KEY (cuit)")
        cur.execute("SELECT count(*) FILTER (WHERE en_mendoza) FROM n")
        res.filas_validas = cur.fetchone()[0]
        # Una actividad por (cuit, código); si viene repetida, gana la de menor orden.
        cur.execute("""
            CREATE TEMP TABLE na ON COMMIT DROP AS
            SELECT DISTINCT ON (cuit, actividad_codigo) cuit, actividad_codigo, orden, estado, vigencia
            FROM arca.stg_rn_actividades WHERE cuit IS NOT NULL
            ORDER BY cuit, actividad_codigo, orden NULLS LAST""")
        cur.execute("ALTER TABLE na ADD PRIMARY KEY (cuit, actividad_codigo)")
        cur.execute("ANALYZE n; ANALYZE na")

        if not linea_base:
            ins = """INSERT INTO arca.cambios (corrida_id, fuente, cuit, campo, valor_anterior, valor_nuevo,
                                               ventana_desde, ventana_hasta) """
            res.altas = _contar(cur, ins + """
                SELECT %(c)s, 'registro_nacional', n.cuit, 'alta', NULL,
                       concat_ws(' | ', n.razon_social, n.tipo_societario, n.dom_fiscal_localidad), %(d)s, %(h)s
                FROM n LEFT JOIN arca.rn_sociedades s USING (cuit) WHERE s.cuit IS NULL AND n.en_mendoza""", p)
            res.reapariciones = _contar(cur, ins + """
                SELECT %(c)s, 'registro_nacional', s.cuit, 'reaparicion', s.ausente_desde::text, NULL, %(d)s, %(h)s
                FROM arca.rn_sociedades s JOIN n USING (cuit) WHERE NOT s.presente""", p)
            res.ausencias = _contar(cur, ins + """
                SELECT %(c)s, 'registro_nacional', s.cuit, 'ausencia', s.razon_social, NULL, %(d)s, %(h)s
                FROM arca.rn_sociedades s
                WHERE s.presente AND NOT EXISTS (SELECT 1 FROM n WHERE n.cuit = s.cuit)""", p)
            valores = ", ".join(f"('{c}', s.{c}, n.{c})" for c in _RN_CAMPOS_EVENTO)
            cur.execute(ins + f"""
                SELECT %(c)s, 'registro_nacional', s.cuit, v.campo, v.antes, v.despues, %(d)s, %(h)s
                FROM arca.rn_sociedades s JOIN n USING (cuit)
                CROSS JOIN LATERAL (VALUES {valores}) v(campo, antes, despues)
                WHERE v.antes IS DISTINCT FROM v.despues
                UNION ALL
                SELECT %(c)s, 'registro_nacional', s.cuit, 'mudanza',
                       CASE WHEN s.en_mendoza THEN 'MENDOZA' ELSE coalesce(s.dom_fiscal_provincia, '?') END,
                       CASE WHEN n.en_mendoza THEN 'MENDOZA' ELSE coalesce(n.dom_fiscal_provincia, '?') END,
                       %(d)s, %(h)s
                FROM arca.rn_sociedades s JOIN n USING (cuit) WHERE s.en_mendoza <> n.en_mendoza
                RETURNING campo""", p)
            for (campo,) in cur.fetchall():
                res.detalle[campo] = res.detalle.get(campo, 0) + 1

            # Actividades, solo de sociedades que ya estaban (las altas ya tienen su evento).
            cur.execute(ins + """
                SELECT %(c)s, 'registro_nacional', na.cuit, 'actividad_alta', NULL,
                       na.actividad_codigo || ':' || coalesce(na.estado, ''), %(d)s, %(h)s
                FROM na JOIN arca.rn_sociedades s USING (cuit)
                LEFT JOIN arca.rn_actividades a USING (cuit, actividad_codigo)
                WHERE a.cuit IS NULL
                UNION ALL
                SELECT %(c)s, 'registro_nacional', a.cuit, 'actividad_baja',
                       a.actividad_codigo || ':' || coalesce(a.estado, ''), NULL, %(d)s, %(h)s
                FROM arca.rn_actividades a JOIN n USING (cuit)
                WHERE NOT EXISTS (SELECT 1 FROM na WHERE na.cuit = a.cuit AND na.actividad_codigo = a.actividad_codigo)
                UNION ALL
                SELECT %(c)s, 'registro_nacional', a.cuit, 'actividad_estado',
                       a.actividad_codigo || ':' || coalesce(a.estado, ''),
                       na.actividad_codigo || ':' || coalesce(na.estado, ''), %(d)s, %(h)s
                FROM arca.rn_actividades a JOIN na USING (cuit, actividad_codigo)
                WHERE a.estado IS DISTINCT FROM na.estado
                RETURNING campo""", p)
            for (campo,) in cur.fetchall():
                res.detalle[campo] = res.detalle.get(campo, 0) + 1
            res.cambios = sum(res.detalle.values())

            if tope is not None and foto_actual and res.eventos > tope * foto_actual:
                raise TopeSuperado(
                    f"{res.eventos} eventos sobre {foto_actual} ({res.eventos / foto_actual:.1%}) "
                    f"superan el tope de {tope:.0%}"
                )

        # Foto actual de sociedades.
        sets = ", ".join(f"{c} = n.{c}" for c in _RN_COLUMNAS if c != "cuit")
        distinto = " OR ".join(f"s.{c} IS DISTINCT FROM n.{c}" for c in _RN_COLUMNAS if c != "cuit")
        cur.execute(f"""
            UPDATE arca.rn_sociedades s SET {sets}, presente = true, ausente_desde = NULL, actualizado_en = %(h)s
            FROM n WHERE s.cuit = n.cuit AND (NOT s.presente OR {distinto})""", p)
        cur.execute(f"""
            INSERT INTO arca.rn_sociedades ({cols}, presente, visto_desde, actualizado_en)
            SELECT {cols_n}, true, %(h)s, %(h)s
            FROM n LEFT JOIN arca.rn_sociedades s USING (cuit) WHERE s.cuit IS NULL AND n.en_mendoza""", p)
        cur.execute("""
            UPDATE arca.rn_sociedades s SET presente = false, ausente_desde = %(h)s, actualizado_en = %(h)s
            WHERE s.presente AND NOT EXISTS (SELECT 1 FROM n WHERE n.cuit = s.cuit)""", p)
        # Foto actual de actividades (solo de sociedades presentes en el archivo).
        cur.execute("""
            DELETE FROM arca.rn_actividades a USING n
            WHERE a.cuit = n.cuit
              AND NOT EXISTS (SELECT 1 FROM na WHERE na.cuit = a.cuit AND na.actividad_codigo = a.actividad_codigo)""")
        cur.execute("""
            INSERT INTO arca.rn_actividades (cuit, actividad_codigo, orden, estado, vigencia)
            SELECT na.cuit, na.actividad_codigo, na.orden, na.estado, na.vigencia
            FROM na JOIN arca.rn_sociedades s USING (cuit)
            ON CONFLICT (cuit, actividad_codigo) DO UPDATE
              SET orden = EXCLUDED.orden, estado = EXCLUDED.estado, vigencia = EXCLUDED.vigencia
              WHERE (arca.rn_actividades.orden, arca.rn_actividades.estado, arca.rn_actividades.vigencia)
                    IS DISTINCT FROM (EXCLUDED.orden, EXCLUDED.estado, EXCLUDED.vigencia)""")
        cur.execute("TRUNCATE arca.stg_rn_sociedades, arca.stg_rn_actividades")
        actualizar_corrida(cur, cid, estado="ok", filas_validas=res.filas_validas, altas=res.altas,
                           ausencias=res.ausencias, reapariciones=res.reapariciones, cambios=res.cambios)
    conn.commit()
    return res


def vacuum(conn, tablas: tuple[str, ...]) -> None:
    viejo = conn.autocommit
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for t in tablas:
                cur.execute(f"VACUUM (ANALYZE) {t}")
    finally:
        conn.autocommit = viejo
