"""
transformaciones.py — funciones compartidas del job diario.

Este archivo es intencionalmente autocontenido y separado del flujo de
extracción/migración manual ya construido (`extraer_sociedades.py`,
`post_procesar_excel.py`, `migrar_a_postgres.py` en la raíz del repo, usados
para backfills/rebuilds bajo demanda): esos archivos originales no se tocan.
El job diario corre en cambio contra las copias autocontenidas de
`job diario/dependencias_externas/` (incluida `normalizacion.py`, importado
más abajo) — esas copias sí se modifican libremente para optimizar el caso de
uso diario (1 boletín/día), sin arriesgar el camino manual ya validado.

Dos grupos de funciones:

  1. Funciones puras de parseo/formato — copiadas literal de
     `migrar_a_postgres.py` (norm_key, split_multi, clean_cuit, parse_fecha,
     parse_pct, parse_money, truncar, parece_empresa, TIPO_SOCIEDAD_ALIAS,
     Lookup, conectar). Si el bulk cambia esta lógica en el futuro, replicar acá
     a mano — es una duplicación deliberada, no un descuido.

  2. Funciones NUEVAS de resolución de identidad contra Postgres EN VIVO
     (resolver_sociedad, resolver_persona, resolver_socio_juridico, depto_id,
     localidad_id, domicilio_id). Seguyen la MISMA regla de precedencia que usa
     `migrar_a_postgres.py` (CUIT → documento → nombre-incompleto-con-upgrade →
     nombre para personas; CUIT → nombre para socios jurídicos) pero resuelven
     con SELECT/UPDATE contra la base real en vez de diccionarios en memoria
     sobre un Excel completo — porque acá NO se puede asumir que las tablas
     están vacías (a diferencia del bulk, que arranca con TRUNCATE).
"""

import logging
import os
import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation

import pandas as pd
import psycopg2

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "dependencias_externas"))
from normalizacion import normalizar_nombre, separar_forma_societaria  # noqa: E402  (copia autocontenida, solo se importa)


# ── 1. Funciones puras — copiadas de migrar_a_postgres.py ───────────────────

TIPO_SOCIEDAD_ALIAS = {
    "S.A.S.":               "Sociedad por Acciones Simplificada",
    "S.A.":                 "Sociedad Anonima",
    "S.A.U.":               "Sociedad Anonima",
    "S.R.L.":               "Sociedad de Responsabilidad Limitada",
    "Asociacion Civil":     "Asociacion Civil",
    "Asociación Civil":     "Asociacion Civil",
    "Union Transitoria":    "Union Transitoria",
    "Unión Transitoria":    "Union Transitoria",
    "Fundacion":            "Fundacion",
    "Fundación":            "Fundacion",
    "Fideicomiso":          "Fideicomiso",
    "Cooperativa":          "Cooperativa",
    "Sucursal Extranjera":  "Sucursal Extranjera",
    "Sociedad Civil":       "Sociedad Civil",
    "Otro":                 "Otro",
}


def norm_key(s) -> str:
    """Clave para matching de lookups: sin acentos, minúsculas, espacios colapsados."""
    if s is None:
        return ""
    s = unicodedata.normalize("NFD", str(s))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s).strip().lower()


def es_vacio(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() in ("", "nan", "None")


def texto(v):
    """Devuelve el texto limpio o None."""
    if es_vacio(v):
        return None
    return str(v).strip()


def split_multi(v, n=None):
    """
    Parte un valor multi-socio por ';'. Devuelve lista de strings (o None por
    elemento vacío). Si se pasa n, rellena/recorta a longitud n (alineación
    posicional con "Nombres de los socios").
    """
    if es_vacio(v):
        partes = []
    else:
        partes = [p.strip() for p in str(v).split(";")]
        partes = [p if p not in ("", "nan", "None") else None for p in partes]
    if n is not None:
        if len(partes) < n:
            partes = partes + [None] * (n - len(partes))
        elif len(partes) > n:
            partes = partes[:n]
    return partes


def clean_cuit(v):
    """Devuelve el CUIT solo si son 11 dígitos (respeta el CHECK del esquema), si no None."""
    if es_vacio(v):
        return None
    s = str(v).strip()
    if s.endswith(".0"):
        s = s[:-2]
    s = re.sub(r"\D", "", s)
    return s if re.fullmatch(r"\d{11}", s) else None


_PREFIJOS_TIPO_DOC = {"DNI": "DNI", "CI": "CI", "PAS": "PAS", "LE": "LE", "LC": "LC"}


def parse_documento(v):
    """
    Documento de identidad -> (tipo_documento, documento), o (None, None) si
    está vacío. `extraer_sociedades.py` (ver `normalizar_dnis()` ahí) ya
    marca los documentos NO argentinos con un prefijo "XX: numero" (ej.
    "CI: 4523678", "PAS: ABC123456") y deja los DNI argentinos sin prefijo.

    Sin prefijo -> se asume DNI argentino (caso típico): se limpian todos
    los caracteres no numéricos, igual que antes.
    Con prefijo reconocido -> el tipo real (CI/PAS/LE/LC) en vez de
    hardcodear 'DNI', y el número se limpia dejando SOLO puntuación/espacios
    (no dígitos) porque pasaportes y algunas cédulas son alfanuméricos —
    limpiarlos con \\D (solo dígitos) mutila el número real.
    """
    if es_vacio(v):
        return None, None
    s = str(v).strip()
    if s.endswith(".0"):
        s = s[:-2]
    m = re.match(r"^([A-Za-z]{2,3})\s*:\s*(.+)$", s)
    if m:
        tipo = _PREFIJOS_TIPO_DOC.get(m.group(1).upper(), m.group(1).upper())
        numero = re.sub(r"[^A-Za-z0-9]", "", m.group(2)).upper()
        return (tipo, numero[:30]) if numero else (None, None)
    numero = re.sub(r"\D", "", s)
    return ("DNI", numero[:30]) if numero else (None, None)


def parse_fecha(v):
    """DD/MM/YYYY (o datetime/Timestamp de Excel) -> date, o None."""
    if es_vacio(v):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, pd.Timestamp):
        return v.date()
    if hasattr(v, "year") and hasattr(v, "month") and hasattr(v, "day"):
        try:
            return datetime(v.year, v.month, v.day).date()
        except (ValueError, TypeError):
            pass
    s = str(v).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_pct(v):
    """'33,33%' -> Decimal('33.3333'). None si vacío/ inválido."""
    if es_vacio(v):
        return None
    s = str(v).strip().replace("%", "").replace(",", ".").strip()
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    return d if 0 <= d <= Decimal("999.9999") else None


def parse_money(v):
    """Capital -> Decimal, o None. Tolera separadores de miles y '$'."""
    if es_vacio(v):
        return None
    if isinstance(v, (int, float)):
        try:
            return Decimal(str(v))
        except InvalidOperation:
            return None
    s = re.sub(r"[^\d,.-]", "", str(v))
    if s.count(",") and s.count("."):        # 1.234.567,89 -> 1234567.89
        s = s.replace(".", "").replace(",", ".")
    elif s.count(","):                        # 1234,56 -> 1234.56
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def truncar(s, n):
    """Recorta un texto a n caracteres (para columnas varchar acotadas)."""
    if s is None:
        return None
    s = str(s)
    return s[:n] if len(s) > n else s


# ── Funciones puras NUEVAS (no vienen del bulk; migrar_a_postgres.py tiene
#    su propia copia de las mismas reglas) ────────────────────────────────────

# Rango aceptado para sociedades.duracion_anios: el típico es 99 años (máximo
# habitual en estatutos); se deja margen hasta 999 por si alguna escritura
# fija algo más largo, y se descarta todo lo demás (0, negativos, un número
# que en realidad era otra cosa) en vez de cargar basura.
DURACION_MAX_ANIOS = 999


def parse_duracion(v):
    """'99', '99 años', 99.0 -> 99. None si vacío, no numérico o fuera de rango.

    "Indeterminado"/"ilimitado" no tienen número y quedan en None (el prompt
    pide dejarlo vacío en ese caso, esto es la red de seguridad)."""
    if es_vacio(v):
        return None
    if isinstance(v, (int, float)):
        n = int(v) if float(v).is_integer() else None
    else:
        m = re.search(r"\d+", str(v))
        n = int(m.group(0)) if m else None
    return n if n is not None and 1 <= n <= DURACION_MAX_ANIOS else None


_RE_EMAIL = re.compile(r"^[^@\s;,]+@[^@\s;,]+\.[^@\s;,]+$")


def clean_email(v):
    """Email válido (con @ y dominio) o None. La extracción devuelve "N/A"
    cuando no hay email, y a veces el LLM pierde la arroba
    ("juanperezgmail.com"): ninguno de los dos se carga."""
    t = texto(v)
    if t is None or not _RE_EMAIL.match(t):
        return None
    return truncar(t, 255)


def parse_fecha_nacimiento(v):
    """parse_fecha() + descarte de fechas imposibles para una persona viva
    que firma un acto (futuras o anteriores a 1900): casi siempre son una
    fecha del acto o de un documento que el LLM puso en la posición
    equivocada, y es preferible no cargar nada a cargar un dato falso."""
    f = parse_fecha(v)
    if f is None or f.year < 1900 or f > datetime.now().date():
        return None
    return f


# Detección de nombres de sociedad colados en la columna de personas físicas
# (mis-extracción del LLM: a veces una empresa aparece listada como "socio" en
# vez de como "socio jurídico"). Se evalúa sobre el nombre ya normalizado.
_RE_EMPRESA = re.compile(
    r"(?:^|\s)(SOCIEDAD|COOPERATIVA|FUNDACION|ASOCIACION|FIDEICOMISO|MUNICIPALIDAD|CONSORCIO|SAPEM)(?:\s|$)"
    r"|\s(SA|SAS|SAU|SRL|SCA|SCS|SC|UTE|SASU)$"
)


def parece_empresa(nombre) -> bool:
    """True si el nombre parece una razón social (no una persona física)."""
    if es_vacio(nombre):
        return False
    return bool(_RE_EMPRESA.search(normalizar_nombre(nombre)))


def conectar():
    url = os.environ.get("DATABASE_URL")
    if url:
        return psycopg2.connect(url)
    return psycopg2.connect(
        host=os.environ.get("PGHOST", "localhost"),
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ.get("PGDATABASE", "boletin_sociedades"),
        user=os.environ.get("PGUSER", "boletin_admin"),
        password=os.environ.get("PGPASSWORD", "boletin_dev_password"),
    )


class Lookup:
    """
    Cache get-or-create para una tabla catálogo (id + nombre). Precarga las filas
    existentes (respeta seeds) y matchea sin acentos/mayúsculas; inserta las nuevas.
    Ya es correcta para uso incremental tal cual (no asume tablas vacías: hace
    SELECT antes de insertar).
    """
    def __init__(self, cur, tabla):
        self.cur = cur
        self.tabla = tabla
        self.cache = {}
        cur.execute(f"SELECT id, nombre FROM {tabla}")
        for _id, nombre in cur.fetchall():
            self.cache[norm_key(nombre)] = _id

    def get(self, nombre):
        if es_vacio(nombre):
            return None
        k = norm_key(nombre)
        if k in self.cache:
            return self.cache[k]
        self.cur.execute(
            f"INSERT INTO {self.tabla} (nombre) VALUES (%s) RETURNING id",
            (truncar(str(nombre).strip(), 80),),
        )
        _id = self.cur.fetchone()[0]
        self.cache[k] = _id
        # Cualquier string nuevo que devuelva el LLM (típicamente en
        # tipos_acto/roles) entra acá sin revisión previa — un cargo raro o un
        # tipo de acto con un typo crea catálogo nuevo en producción sin que
        # nadie se entere. Loguear para poder auditarlo (ver heartbeat/logs).
        logging.getLogger("transformaciones").warning(
            f"Catálogo nuevo creado en '{self.tabla}': {nombre!r} (id={_id}) — revisar si es legítimo o un typo del LLM."
        )
        return _id


def tipo_soc_id(lookup_tipo_sociedad: Lookup, valor):
    """Mapea el string crudo del Excel ('S.A.S.', 'S.R.L.', ...) al id de tipos_sociedad."""
    if es_vacio(valor):
        return None
    canon = TIPO_SOCIEDAD_ALIAS.get(str(valor).strip(), "Otro")
    return lookup_tipo_sociedad.get(canon)


# ── 2. Resolución de identidad contra Postgres EN VIVO (nuevo) ───────────────

def get_or_create_provincia_mendoza(cur) -> int:
    cur.execute("SELECT id FROM provincias WHERE nombre = 'Mendoza'")
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute("INSERT INTO provincias (nombre) VALUES ('Mendoza') RETURNING id")
    return cur.fetchone()[0]


def depto_id(cur, provincia_id: int, nombre, cache: dict):
    """Get-or-create de un departamento, respetando UNIQUE(provincia_id, nombre)."""
    if es_vacio(nombre):
        return None
    k = norm_key(nombre)
    if k in cache:
        return cache[k]
    # No hay forma de matchear "sin acentos/mayúsculas" en SQL puro sin una
    # función propia — se trae todo (son ~18 departamentos) y se compara en
    # Python con norm_key, igual que hace el Lookup de arriba.
    cur.execute("SELECT id, nombre FROM departamentos WHERE provincia_id = %s", (provincia_id,))
    for _id, nom in cur.fetchall():
        cache[norm_key(nom)] = _id
    if k in cache:
        return cache[k]
    cur.execute(
        "INSERT INTO departamentos (nombre, provincia_id) VALUES (%s, %s) RETURNING id",
        (truncar(str(nombre).strip(), 120), provincia_id),
    )
    _id = cur.fetchone()[0]
    cache[k] = _id
    return _id


def localidad_id(cur, provincia_id: int, dep_nombre, loc_nombre, dep_cache: dict, loc_cache: dict):
    """Get-or-create de una localidad, respetando UNIQUE(departamento_id, nombre).

    Si no hay `loc_nombre` (la mayoría de los casos: el LLM extrae un
    "Departamento" vía regex pero rara vez una "Localidad" separada), usa el
    propio nombre del departamento como localidad genérica en vez de
    descartar todo — antes, con `loc_nombre` vacío, esta función devolvía
    None aunque el departamento sí se hubiera detectado bien (mismo bug que
    tenía `migrar_a_postgres.py`, arreglado ahí el 2026-07-17)."""
    did = depto_id(cur, provincia_id, dep_nombre, dep_cache)
    if did is None:
        return None
    nombre_loc = loc_nombre if not es_vacio(loc_nombre) else dep_nombre
    k = (did, norm_key(nombre_loc))
    if k in loc_cache:
        return loc_cache[k]
    cur.execute("SELECT id, nombre FROM localidades WHERE departamento_id = %s", (did,))
    for _id, nom in cur.fetchall():
        loc_cache[(did, norm_key(nom))] = _id
    if k in loc_cache:
        return loc_cache[k]
    cur.execute(
        "INSERT INTO localidades (nombre, departamento_id) VALUES (%s, %s) RETURNING id",
        (truncar(str(nombre_loc).strip(), 120), did),
    )
    _id = cur.fetchone()[0]
    loc_cache[k] = _id
    return _id


def domicilio_id(cur, provincia_id: int, completo, calle, dep, loc, dep_cache: dict, loc_cache: dict):
    """
    Crea un domicilio nuevo (sin dedup contra domicilios existentes: la tabla no
    tiene un UNIQUE natural sobre su texto, y el volumen diario es tan chico que
    no vale la pena la complejidad de un dedup aproximado — es una simplificación
    deliberada, documentada, no un descuido).
    """
    comp = texto(completo)
    calle_t = texto(calle)
    # loc por sí sola (sin dep) no alcanza para resolver depto_id — ver
    # localidad_id() de arriba, que ahora exige dep_nombre.
    loc_id = localidad_id(cur, provincia_id, dep, loc, dep_cache, loc_cache) if dep else None
    if comp is None and calle_t is None and loc_id is None:
        return None
    cur.execute(
        "INSERT INTO domicilios (domicilio_completo, calle, localidad_id) VALUES (%s, %s, %s) RETURNING id",
        (comp, truncar(calle_t, 150), loc_id),
    )
    return cur.fetchone()[0]


# Formas comerciales que se pueden comparar sin mirar cómo está escrito el sufijo.
_FORMA_POR_TIPO = {
    "sociedad por acciones simplificada":   "SAS",
    "sas":                                  "SAS",
    "sociedad anonima":                     "SA",
    "sa":                                   "SA",
    "sau":                                  "SA",
    "sociedad de responsabilidad limitada": "SRL",
    "srl":                                  "SRL",
}
# Con estos tipos el sufijo del nombre no identifica a la entidad (una unión
# transitoria se llama «X S.A. - Y S.R.L.»): solo vale el nombre exacto.
_TIPOS_SIN_FORMA = {
    "asociacion civil", "union transitoria", "fundacion", "fideicomiso",
    "cooperativa", "sucursal extranjera", "sociedad civil",
}


def _tipo_clave(tipo) -> str:
    if es_vacio(tipo):
        return ""
    tipo = str(tipo).strip()
    return norm_key(TIPO_SOCIEDAD_ALIAS.get(tipo, tipo))


def _clave_y_forma(nombre, tipo) -> tuple[str, str | None]:
    """(clave, forma) de una sociedad; forma None = no comparar por clave."""
    base, forma = separar_forma_societaria(nombre)
    tipo = _tipo_clave(tipo)
    if tipo in _TIPOS_SIN_FORMA:
        return base, None
    return base, forma or _FORMA_POR_TIPO.get(tipo)


def _resolver_por_clave(cur, cuit_v, nombre_normalizado, tipo):
    """
    Última chance antes de crear: la misma sociedad escrita distinto («X S.A.» /
    «X Sociedad Anónima», «Terra Mater» / «Terramater»). Devuelve el id solo si
    hay UN candidato con la misma clave y forma societaria, y los CUIT no se
    contradicen. Si cambia la forma no se une: puede ser una transformación o
    una sociedad distinta, y eso no se decide por el nombre.

    Consulta la base cada vez (sin índice en memoria) para ver también las
    sociedades creadas un rato antes en la misma transacción.
    """
    base, forma = _clave_y_forma(nombre_normalizado, tipo)
    if not base or forma is None:
        return None
    # El WHERE es un prefiltro por prefijo; la comparación exacta es la de abajo.
    cur.execute(
        "SELECT s.id, s.nombre_normalizado, s.cuit, t.nombre "
        "FROM sociedades s LEFT JOIN tipos_sociedad t ON t.id = s.tipo_sociedad_id "
        "WHERE replace(replace(s.nombre_normalizado, ' Y ', ' '), ' ', '') LIKE %s",
        (base + "%",),
    )
    candidatas, otra_forma = [], []
    for sid, nombre_c, cuit_c, tipo_c in cur.fetchall():
        base_c, forma_c = _clave_y_forma(nombre_c, tipo_c)
        if base_c != base or forma_c is None:
            continue
        if forma_c == forma:
            candidatas.append((sid, cuit_c))
        else:
            otra_forma.append(sid)

    log = logging.getLogger("transformaciones")
    if len(candidatas) == 1:
        sid, cuit_c = candidatas[0]
        if not (cuit_v and cuit_c and cuit_v != cuit_c):
            log.info(f"Sociedad reconocida por nombre sin forma societaria: {nombre_normalizado!r} -> id={sid}")
            return sid
        log.warning(f"{nombre_normalizado!r} se escribe como id={sid} pero tiene otro CUIT: se trata como sociedad distinta.")
    elif candidatas:
        log.warning(
            f"{nombre_normalizado!r} coincide con varias sociedades (ids {sorted(s for s, _ in candidatas)}): "
            "no se une con ninguna — revisar duplicados."
        )
    elif otra_forma:
        log.warning(
            f"{nombre_normalizado!r} ({forma}) se llama como ids {sorted(otra_forma)}, de otra forma societaria: "
            "puede ser una transformación."
        )
    return None


def resolver_sociedad(cur, cuit, nombre_normalizado, cache: dict, tipo=None):
    """
    Busca una sociedad existente por CUIT, por nombre_normalizado y, si no, por
    nombre sin la forma societaria (ver _resolver_por_clave). Devuelve el id o
    None (el caller decide crear). `tipo` es el «Tipo de sociedad» de la fila:
    solo se usa cuando el nombre no dice la forma. `cache` es un dict scoped a la
    transacción del boletín en curso (evita re-consultar si la misma sociedad
    aparece dos veces en el mismo boletín).
    """
    cuit_v = clean_cuit(cuit)
    if cuit_v and cuit_v in cache:
        return cache[cuit_v]
    if nombre_normalizado and nombre_normalizado in cache:
        return cache[nombre_normalizado]
    if cuit_v:
        cur.execute("SELECT id FROM sociedades WHERE cuit = %s", (cuit_v,))
        row = cur.fetchone()
        if row:
            cache[cuit_v] = row[0]
            if nombre_normalizado:
                cache[nombre_normalizado] = row[0]
            return row[0]
    if nombre_normalizado:
        cur.execute("SELECT id FROM sociedades WHERE nombre_normalizado = %s", (nombre_normalizado,))
        row = cur.fetchone()
        if row:
            cache[nombre_normalizado] = row[0]
            if cuit_v:
                cache[cuit_v] = row[0]
            return row[0]
        sid = _resolver_por_clave(cur, cuit_v, nombre_normalizado, tipo)
        if sid is not None:
            cache[nombre_normalizado] = sid
            if cuit_v:
                cache[cuit_v] = sid
            return sid
    return None


def resolver_persona(cur, nombre, doc, cuit, cache: dict):
    """
    Cascada de identidad de persona física, igual a la de `migrar_a_postgres.py`
    (CUIT -> documento -> nombre-incompleto-con-upgrade -> nombre), pero contra
    Postgres en vivo: si encuentra una persona existente que ahora se puede
    completar (por ejemplo, tenía nombre pero no documento, y esta fila trae
    documento), hace UPDATE de los campos vacíos en vez de crear un duplicado.

    Devuelve el id de la persona (existente o recién creada), o None si la fila
    no trae ningún dato utilizable (ni nombre, ni doc, ni cuit).
    """
    nombre_t = texto(nombre)
    cuit_v = clean_cuit(cuit)
    tipo_doc_v, doc_v = parse_documento(doc)
    if nombre_t is None and doc_v is None and cuit_v is None:
        return None
    nkey = normalizar_nombre(nombre_t) if nombre_t else None

    def _upgrade(pid):
        """Completa campos vacíos de la persona ya existente (mismo criterio que el bulk)."""
        campos, valores = [], []
        if cuit_v:
            campos.append("cuit = COALESCE(cuit, %s)"); valores.append(cuit_v)
        if doc_v:
            campos.append("documento = COALESCE(documento, %s)"); valores.append(doc_v)
            campos.append("tipo_documento = COALESCE(tipo_documento, %s)"); valores.append(tipo_doc_v)
        if campos:
            valores.append(pid)
            cur.execute(f"UPDATE personas_fisicas SET {', '.join(campos)} WHERE id = %s", valores)
        return pid

    # 1. Clave fuerte: CUIT o documento ya vistos (cache local, luego Postgres).
    if cuit_v:
        if cuit_v in cache:
            return _upgrade(cache[cuit_v])
        cur.execute("SELECT id FROM personas_fisicas WHERE cuit = %s", (cuit_v,))
        row = cur.fetchone()
        if row:
            cache[cuit_v] = row[0]
            return _upgrade(row[0])
    if doc_v:
        if ("doc", doc_v) in cache:
            return _upgrade(cache[("doc", doc_v)])
        cur.execute("SELECT id FROM personas_fisicas WHERE documento = %s", (doc_v,))
        row = cur.fetchone()
        if row:
            cache[("doc", doc_v)] = row[0]
            return _upgrade(row[0])

    # 2. Aparición CON doc/cuit que completa una persona INCOMPLETA del mismo
    #    nombre (sin documento ni cuit todavía).
    if (doc_v or cuit_v) and nkey:
        cur.execute(
            "SELECT id FROM personas_fisicas WHERE nombre_normalizado = %s "
            "AND documento IS NULL AND cuit IS NULL LIMIT 1",
            (nkey,),
        )
        row = cur.fetchone()
        if row:
            return _upgrade(row[0])

    # 3. Aparición SIN doc/cuit -> reusar cualquier persona de ese nombre.
    if not doc_v and not cuit_v and nkey:
        if ("nom", nkey) in cache:
            return cache[("nom", nkey)]
        cur.execute("SELECT id FROM personas_fisicas WHERE nombre_normalizado = %s LIMIT 1", (nkey,))
        row = cur.fetchone()
        if row:
            cache[("nom", nkey)] = row[0]
            return row[0]

    # 4. Crear persona nueva.
    cur.execute(
        "INSERT INTO personas_fisicas "
        "(nombre, nombre_normalizado, tipo_documento, documento, cuit) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (
            truncar(nombre_t or "(sin nombre)", 255),
            truncar(nkey or (nombre_t or "(sin nombre)").upper(), 255),
            tipo_doc_v,
            doc_v,
            cuit_v,
        ),
    )
    pid = cur.fetchone()[0]
    if cuit_v:
        cache[cuit_v] = pid
    if doc_v:
        cache[("doc", doc_v)] = pid
    if nkey:
        cache.setdefault(("nom", nkey), pid)
    return pid


def completar_persona(cur, pid, profesion, fecha_nacimiento, domicilio_texto, email,
                      provincia_id: int, dep_cache: dict, loc_cache: dict) -> None:
    """
    Completa los datos personales de una persona ya resuelta (recién creada o
    existente) con lo que trae la fila de hoy: profesión, fecha de
    nacimiento, domicilio particular y domicilio electrónico. Mismo criterio
    que `_enriquecer_persona()` del bulk (`migrar_a_postgres.py`): solo llena
    campos vacíos (COALESCE), nunca pisa un valor ya cargado.

    Va separada de `resolver_persona()` a propósito: la identidad se decide
    con nombre/documento/CUIT, y estos campos solo se agregan después. Así la
    firma de `resolver_persona` no cambia para el escribano y los apoderados,
    que no traen estos datos.

    El domicilio particular se crea SOLO si la persona todavía no tiene uno:
    `domicilio_id()` no deduplica (siempre inserta), y crearlo de más dejaría
    una fila huérfana en `domicilios` (mismo cuidado que _upgrade_sociedad en
    cargar_incremental.py). Igual que el bulk, del domicilio particular se
    guarda solo el texto completo (sin desglosar calle/localidad).
    """
    prof_v = truncar(texto(profesion), 120)
    fnac_v = parse_fecha_nacimiento(fecha_nacimiento)
    email_v = clean_email(email)
    dom_t = texto(domicilio_texto)

    dom_id = None
    if dom_t is not None:
        cur.execute("SELECT domicilio_id FROM personas_fisicas WHERE id = %s", (pid,))
        row = cur.fetchone()
        if row is not None and row[0] is None:
            dom_id = domicilio_id(cur, provincia_id, dom_t, None, None, None, dep_cache, loc_cache)

    if prof_v is None and fnac_v is None and email_v is None and dom_id is None:
        return
    cur.execute(
        "UPDATE personas_fisicas SET "
        " profesion = COALESCE(profesion, %s), "
        " fecha_nacimiento = COALESCE(fecha_nacimiento, %s), "
        " domicilio_id = COALESCE(domicilio_id, %s), "
        # NULLIF: la carga bulk dejó "N/A" como email en ~180 personas (el
        # valor de "sin email" de la extracción); se trata como vacío para
        # que un email real lo reemplace cuando la persona reaparece.
        " domicilio_electronico = COALESCE(NULLIF(domicilio_electronico, 'N/A'), %s) "
        "WHERE id = %s",
        (prof_v, fnac_v, dom_id, email_v, pid),
    )


def _espera_publicacion(cur, sid: int) -> bool:
    """
    True si la sociedad existe pero todavía no se publica en la web (alta desde
    el Registro Nacional, migración 074 de la app web). Una oculta por habeas
    data NO cuenta: ver resolver_socio_juridico.
    """
    cur.execute("SELECT 1 FROM sociedades WHERE id = %s AND NOT publicada AND NOT oculta", (sid,))
    return cur.fetchone() is not None


def resolver_socio_juridico(cur, nombre, cuit_raw, cache: dict):
    """
    Resuelve un socio jurídico a la sociedad real (mismo criterio que el bulk:
    CUIT primero, nombre después). Devuelve (miembro_sid, cuit_fallback,
    nombre_fallback) — si no matchea ninguna sociedad existente, se conserva
    CUIT+nombre en el vínculo como fallback (no se pierde la arista).

    Si la sociedad existe pero está sin publicar también va el fallback: la web
    esconde los vínculos hacia lo que no se ve, y el socio desaparecería de una
    ficha pública. Con una OCULTA es al revés: se vincula igual, para que siga
    escondida; el fallback dejaría su nombre escrito a la vista.
    """
    jcuit = clean_cuit(cuit_raw)
    jnkey = normalizar_nombre(nombre) if not es_vacio(nombre) else None
    sid = resolver_sociedad(cur, jcuit, jnkey, cache)
    if sid is not None and not _espera_publicacion(cur, sid):
        return sid, None, None
    return None, jcuit, texto(nombre)
