"""
completar_cuit.py — les pone el CUIT a las sociedades que se cargaron sin él.

El job diario busca el CUIT una sola vez, al cargar el edicto, cruzando el
nombre contra el Registro Nacional de Sociedades. Una sociedad recién publicada
suele no estar todavía en el Registro (o el padrón del servidor es viejo), queda
«sin match» y nadie la vuelve a buscar. Este script repite el cruce contra las
tablas `arca.*`, que el job semanal mantiene al día: no descarga nada, no usa la
API de Claude y no lee los CSV. El job semanal lo corre solo después de actualizar
los padrones (arca_semanal/completar.py); a mano sirve para simular o para una
tanda más grande que el tope de ese paso.

Qué completa, igual que la carga diaria: CUIT, tipo de match, empleador, estado
de Ganancias y de IVA (padrón de AFIP) y actividades CLAE. Solo rellena lo que
está vacío; nunca pisa un dato cargado.

Cuándo acepta un CUIT (ver `decidir`):
  1. «nombre exacto»: un solo CUIT del Registro (Mendoza, vigente) con el mismo
     nombre normalizado, y la fecha de contrato del Registro cierra con la de la
     base: a menos de 90 días de la constitución, o dentro del año previo a la
     publicación (cubre las constituciones cargadas con una fecha equivocada).
  2. «nombre sin forma»: el nombre coincide al sacar la forma societaria («X
     S.A.S.» / «X Sociedad por Acciones Simplificada»), es el mismo tipo de
     sociedad y las fechas están a menos de 30 días.
  Todo lo dudoso (varios CUIT posibles, fecha que no cierra, CUIT ya usado por
  otra sociedad o pedido por dos) queda en «revisar» y no se toca.

Uso (por defecto SIMULA, en una transacción de solo lectura):
    python completar_cuit.py [--desde 2026-01-01] [--informe salida.csv]
    python completar_cuit.py --desde 2026-01-01 --informe salida.csv --aplicar

El informe lista cada sociedad con su CUIT, la regla y las fechas. Guardar el de
`--aplicar`: es la lista exacta de lo que cambió, por si hay que deshacerlo.

Conexión: mismas variables que el resto del repo (DATABASE_URL o
PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD).
"""

import argparse
import csv
import logging
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cargar_incremental as ci
from arca_semanal.parseo import cuit_valido
from transformaciones import conectar, norm_key

log = logging.getLogger("completar_cuit")

DIAS_NOMBRE_EXACTO = 90
DIAS_SIN_FORMA = 30
DIAS_ANTES_DE_PUBLICAR = 365
DIAS_DESPUES_DE_PUBLICAR = 15  # margen para fechas del Registro mal cargadas por poco

# Códigos del padrón de AFIP → nombre en los catálogos de la base. Mismos valores
# que dependencias_externas/preparar_padron.py. Si un estado no existe en el
# catálogo (hoy pasa con «No Corresponde»), el campo queda vacío: acá no se crean
# catálogos nuevos.
GANANCIAS = {"AC": "Activo", "NI": "No Inscripto", "EX": "Exento", "NC": "No Corresponde"}
IVA = {"AC": "Resp. Inscripto", "NI": "No Inscripto", "EX": "Exento", "NA": "No Alcanzado",
       "XN": "Exento No Alc.", "AN": "Activo No Alc."}

# Forma societaria al final de un nombre ya normalizado, y a qué tipo corresponde.
_FORMAS = [
    (r"SOCIEDAD (?:POR )?ACCION(?:ES)? SIMPLIFICADAS?|SOCIEDAD ANONIMA SIMPLIFICADA|SAS|S A S", "SAS"),
    (r"SOCIEDAD ANONIMA UNIPERSONAL|SAU|S A U", "SA"),
    (r"SOCIEDAD DE RESPONSABILIDAD LIMITADA|SRL|S R L", "SRL"),
    (r"SOCIEDAD ANONIMA|SA|S A", "SA"),
]
_RE_FORMAS = [(re.compile(rf"\s+(?:{patron})$"), forma) for patron, forma in _FORMAS]


@dataclass(frozen=True)
class Registro:
    cuit: str
    nombre: str
    fecha: date | None


@dataclass
class Sociedad:
    id: int
    nombre: str
    norm: str
    constitucion: date | None
    publicada: date


@dataclass
class Resultado:
    sociedad: Sociedad
    estado: str  # "aceptado" | "revisar" | "no está"
    detalle: str
    registro: Registro | None = None
    completado: list[str] = field(default_factory=list)


def separar_forma(norm: str) -> tuple[str, str | None]:
    """'X SOCIEDAD POR ACCIONES SIMPLIFICADA' → ('X', 'SAS'). Sin forma reconocible → (norm, None)."""
    for patron, forma in _RE_FORMAS:
        base, n = patron.subn("", norm)
        if n and base:
            return base, forma
    return norm, None


def _cerca(a: date | None, b: date | None, dias: int) -> bool:
    return a is not None and b is not None and abs((a - b).days) <= dias


def _fecha_cierra(s: Sociedad, r: Registro) -> bool:
    if _cerca(r.fecha, s.constitucion, DIAS_NOMBRE_EXACTO):
        return True
    return r.fecha is not None and (
        s.publicada - timedelta(days=DIAS_ANTES_DE_PUBLICAR) <= r.fecha
        <= s.publicada + timedelta(days=DIAS_DESPUES_DE_PUBLICAR)
    )


def decidir(s: Sociedad, por_nombre: dict, por_base: dict) -> Resultado:
    """Aplica las dos reglas del docstring a una sociedad. No mira la base."""
    exactos = por_nombre.get(s.norm, [])
    if exactos:
        if len(exactos) > 1:
            return Resultado(s, "revisar", f"{len(exactos)} CUIT con ese nombre en el Registro")
        r = exactos[0]
        if not _fecha_cierra(s, r):
            return Resultado(s, "revisar", "mismo nombre, pero la fecha del Registro no cierra", r)
        return Resultado(s, "aceptado", "nombre exacto", r)

    base, forma = separar_forma(s.norm)
    if forma is None:
        return Resultado(s, "no está", "")
    parecidos = [r for r in por_base.get((base, forma), []) if _cerca(r.fecha, s.constitucion, DIAS_SIN_FORMA)]
    if len(parecidos) > 1:
        return Resultado(s, "revisar", f"{len(parecidos)} CUIT con ese nombre sin la forma societaria")
    if parecidos:
        return Resultado(s, "aceptado", "nombre sin forma", parecidos[0])
    return Resultado(s, "no está", "")


def descartar_choques(resultados: list[Resultado], cuits_en_uso: dict[str, int]) -> None:
    """`sociedades.cuit` es UNIQUE: lo que ya tiene dueño, o lo piden dos, va a revisión."""
    pedidos = Counter(r.registro.cuit for r in resultados if r.estado == "aceptado")
    for r in resultados:
        if r.estado != "aceptado":
            continue
        cuit = r.registro.cuit
        if not cuit_valido(cuit):
            r.estado, r.detalle = "revisar", "CUIT con dígito verificador inválido"
        elif cuit in cuits_en_uso:
            r.estado, r.detalle = "revisar", f"ese CUIT ya es de la sociedad {cuits_en_uso[cuit]}"
        elif pedidos[cuit] > 1:
            r.estado, r.detalle = "revisar", f"{pedidos[cuit]} sociedades coinciden con ese CUIT"


# ── Base de datos ────────────────────────────────────────────────────────────

def analizar(cur, desde: date) -> list[Resultado]:
    """Sociedades sin CUIT con una constitución publicada desde `desde`, ya decididas. Solo lee."""
    cur.execute(
        """SELECT s.id, s.nombre, s.nombre_normalizado, s.fecha_constitucion, min(b.fecha)::date
             FROM sociedades s
             JOIN actos a ON a.sociedad_id = s.id
             JOIN tipos_acto t ON t.id = a.tipo_acto_id AND t.nombre = 'Constitucion'
             JOIN boletines b ON b.id = a.boletin_id
            WHERE s.cuit IS NULL AND NOT s.oculta
            GROUP BY s.id
           HAVING min(b.fecha) >= %s
            ORDER BY min(b.fecha), s.id""",
        (desde,),
    )
    sociedades = [Sociedad(*fila) for fila in cur.fetchall()]

    cur.execute(
        """SELECT cuit::text, razon_social_norm, fecha_contrato_social
             FROM arca.rn_sociedades
            WHERE en_mendoza AND presente AND razon_social_norm <> ''"""
    )
    por_nombre, por_base = defaultdict(list), defaultdict(list)
    for fila in cur.fetchall():
        r = Registro(*fila)
        por_nombre[r.nombre].append(r)
        base, forma = separar_forma(r.nombre)
        if forma:
            por_base[(base, forma)].append(r)

    cur.execute("SELECT cuit, id FROM sociedades WHERE cuit IS NOT NULL")
    en_uso = dict(cur.fetchall())

    resultados = [decidir(s, por_nombre, por_base) for s in sociedades]
    descartar_choques(resultados, en_uso)
    return resultados


def _leer_padron(cur, cuits: list[str]) -> dict:
    cur.execute(
        "SELECT cuit::text, ganancias, iva, empleador FROM arca.padron_pj WHERE presente AND cuit = ANY(%s::bigint[])",
        (cuits,),
    )
    return {c: (g, i, e) for c, g, i, e in cur.fetchall()}


def _leer_actividades(cur, cuits: list[str]) -> dict:
    cur.execute(
        """SELECT cuit::text, actividad_codigo, orden, estado FROM arca.rn_actividades
            WHERE cuit = ANY(%s::bigint[]) ORDER BY cuit, orden NULLS LAST, actividad_codigo""",
        (cuits,),
    )
    acts = defaultdict(list)
    for cuit, codigo, orden, estado in cur.fetchall():
        acts[cuit].append((str(codigo), "" if orden is None else str(orden), estado or ""))
    return acts


def _catalogo(cur, tabla: str) -> dict[str, int]:
    cur.execute(f"SELECT nombre, id FROM {tabla}")
    return {norm_key(nombre): _id for nombre, _id in cur.fetchall()}


def preparar_cambios(cur, aceptados: list[Resultado]) -> list[dict]:
    """Los valores a escribir para cada aceptado. Solo lee; anota en cada resultado qué se completa."""
    cuits = [r.registro.cuit for r in aceptados]
    padron, actividades = _leer_padron(cur, cuits), _leer_actividades(cur, cuits)
    ganancias, iva = _catalogo(cur, "estados_ganancias"), _catalogo(cur, "estados_iva")
    match = _catalogo(cur, "tipos_match_arca")[norm_key("exacto")]
    cambios = []
    for r in aceptados:
        cuit = r.registro.cuit
        g, i, e = padron.get(cuit, ("", "", ""))
        cambio = {
            "id": r.sociedad.id,
            "cuit": cuit,
            "match": match,
            "ganancias": ganancias.get(norm_key(GANANCIAS.get(g, ""))),
            "iva": iva.get(norm_key(IVA.get(i, ""))),
            "empleador": {"S": True, "N": False}.get(e),
            "actividades": actividades.get(cuit, []),
        }
        r.completado = ["cuit"] + [k for k in ("ganancias", "iva", "empleador") if cambio[k] is not None]
        if cambio["actividades"]:
            r.completado.append("actividades")
        cambios.append(cambio)
    return cambios


def aplicar(cur, cambios: list[dict]) -> int:
    """Escribe los cambios en la transacción abierta (el COMMIT lo hace quien llama)."""
    cur.execute("SELECT codigo FROM grupos_clae")
    lookups = {"grupos_validos": {f[0] for f in cur.fetchall()}, "desc_clae": ci._cargar_desc_clae()}
    escritos = 0
    for c in cambios:
        cur.execute(
            """UPDATE sociedades SET
                 cuit = %(cuit)s,
                 tipo_match_arca_id = %(match)s,
                 empleador = COALESCE(empleador, %(empleador)s),
                 estado_ganancias_id = COALESCE(estado_ganancias_id, %(ganancias)s),
                 estado_iva_id = COALESCE(estado_iva_id, %(iva)s)
               WHERE id = %(id)s AND cuit IS NULL""",
            c,
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"La sociedad {c['id']} cambió desde el análisis; no se aplica nada.")
        escritos += 1
        if c["actividades"]:
            codigos, ordenes, estados = zip(*c["actividades"])
            ci._insertar_actividades_clae(
                cur, c["id"],
                {"clae_codigos": ",".join(codigos), "clae_orden": ",".join(ordenes), "clae_estados": ",".join(estados)},
                lookups,
            )
    return escritos


# ── Salida ───────────────────────────────────────────────────────────────────

def escribir_informe(ruta: str, resultados: list[Resultado]) -> None:
    salida = sys.stdout if ruta == "-" else open(ruta, "w", newline="", encoding="utf-8")
    try:
        w = csv.writer(salida)
        w.writerow(["estado", "detalle", "sociedad_id", "nombre", "publicada", "constitucion_base",
                    "cuit", "nombre_registro", "contrato_registro", "completa"])
        for r in sorted(resultados, key=lambda r: (r.estado, r.detalle, r.sociedad.publicada)):
            s, reg = r.sociedad, r.registro
            w.writerow([r.estado, r.detalle, s.id, s.nombre, s.publicada, s.constitucion or "",
                        reg.cuit if reg else "", reg.nombre if reg else "", (reg.fecha or "") if reg else "",
                        " ".join(r.completado)])
    finally:
        if salida is not sys.stdout:
            salida.close()


def resumir(resultados: list[Resultado]) -> None:
    log.info(f"Sociedades sin CUIT analizadas: {len(resultados)}")
    for (estado, detalle), n in sorted(Counter((r.estado, re.sub(r"\d{3,}", "N", r.detalle)) for r in resultados).items()):
        log.info(f"  {estado:9} {n:5}  {detalle}")
    campos = Counter(c for r in resultados for c in r.completado)
    log.info("Campos que se completan: " + (", ".join(f"{c} {n}" for c, n in campos.most_common()) or "ninguno"))
    meses = defaultdict(Counter)
    for r in resultados:
        meses[r.sociedad.publicada.strftime("%Y-%m")][r.estado] += 1
    if len(meses) <= 24:
        for mes, c in sorted(meses.items()):
            log.info(f"  {mes}: {c['aceptado']} de {sum(c.values())}")


def correr(desde: date, aplicar_cambios: bool, informe: str | None, conn=None) -> list[Resultado]:
    conn_propia = conn is None
    if conn_propia:
        conn = conectar()
        # Postgres rechaza cualquier escritura en la simulación, aunque hubiera un error en este script.
        conn.set_session(readonly=not aplicar_cambios, autocommit=False)
    cur = conn.cursor()
    try:
        if aplicar_cambios:
            # El mismo lock que el job diario: no pueden cargar y completar a la vez.
            cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (ci.LOCK_KEY,))
            if not cur.fetchone()[0]:
                raise RuntimeError("El job diario está corriendo; probar de nuevo cuando termine.")
        resultados = analizar(cur, desde)
        cambios = preparar_cambios(cur, [r for r in resultados if r.estado == "aceptado"])
        resumir(resultados)
        if informe:
            escribir_informe(informe, resultados)
        if aplicar_cambios:
            n = aplicar(cur, cambios)
            if conn_propia:
                conn.commit()
            log.info(f"APLICADO: {n} sociedades con CUIT nuevo.")
        else:
            log.info(f"SIMULACIÓN: se completarían {len(cambios)} sociedades. No se escribió nada.")
        return resultados
    except Exception:
        conn.rollback()
        raise
    finally:
        if conn_propia:
            conn.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Completa el CUIT de sociedades cargadas sin él (simula salvo --aplicar).")
    ap.add_argument("--desde", type=date.fromisoformat, default=date(date.today().year, 1, 1),
                    help="primera publicación desde esta fecha (por defecto, el 1 de enero de este año)")
    ap.add_argument("--informe", metavar="CSV", help="guarda el detalle por sociedad («-» para la salida estándar)")
    ap.add_argument("--aplicar", action="store_true", help="escribe los cambios (sin esto, solo simula)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stderr)
    correr(args.desde, args.aplicar, args.informe)


if __name__ == "__main__":
    main()
