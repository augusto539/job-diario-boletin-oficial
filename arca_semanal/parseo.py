"""
Lectores EN FLUJO de los padrones: leen el zip línea por línea, sin
descomprimirlo a disco y sin cargarlo entero en memoria. Cada lector hace UNA
sola pasada y escribe a la vez:

  1. un .tsv para COPY a las tablas de staging de Postgres;
  2. (opcional) el CSV para el job diario, con las MISMAS columnas y el
     mismo formato que generaban preparar_padron.py / limpiar_padron.py con
     pandas, para que post_procesar_excel.py lo lea sin cambios;
  3. (opcional) una copia .gz de la foto filtrada, para el histórico.

La memoria no depende del tamaño del archivo (medido: ~18 MB). Lo único que
se guarda en memoria es el conjunto de CUIT del Registro que ya seguimos
(~56 mil enteros, unos pocos MB), para detectar mudanzas fuera de Mendoza.
"""

from __future__ import annotations

import csv
import gzip
import io
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

# normalizacion.py es puro (re + unicodedata): importarlo no arrastra pandas.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dependencias_externas"))
from normalizacion import normalizar_nombre  # noqa: E402

PREFIJOS_PJ = ("30", "33", "34")
GANANCIAS_OK = {"AC", "NI", "EX", "NC"}
IVA_OK = {"AC", "NI", "EX", "NA", "XN", "AN"}
EMPLEADOR_OK = {"S", "N", ""}
ESTADO_ACTIVIDAD_OK = {"AC", "BD", ""}

# Traducciones del CSV del job diario (idénticas a preparar_padron.py). En la
# BASE se guardan los códigos crudos; esto es solo para el CSV compatible.
_GANANCIAS_TXT = {"AC": "Activo", "NI": "No Inscripto", "EX": "Exento", "NC": "No Corresponde"}
_IVA_TXT = {
    "AC": "Resp. Inscripto", "NI": "No Inscripto", "EX": "Exento",
    "NA": "No Alcanzado", "XN": "Exento No Alc.", "AN": "Activo No Alc.",
}

_PESOS_CUIT = (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)
_RE_FECHA_8 = re.compile(r"(20\d{6})")
_RE_FECHA_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_RE_FECHA_HORA = re.compile(r"^(\d{4}-\d{2}-\d{2})[-T ](\d{2}:\d{2})")


def cuit_valido(cuit: str) -> bool:
    """Dígito verificador de CUIT (módulo 11)."""
    if len(cuit) != 11 or not cuit.isdigit():
        return False
    resto = sum(int(d) * p for d, p in zip(cuit[:10], _PESOS_CUIT)) % 11
    dv = 0 if resto == 0 else 11 - resto
    return dv != 10 and dv == int(cuit[10])


def _tsv(v) -> str:
    """Un valor en formato texto de COPY: \\N es NULL; se escapan \\, tab y saltos."""
    if v is None:
        return r"\N"
    s = str(v)
    if "\\" in s or "\t" in s or "\n" in s or "\r" in s:
        s = s.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")
    return s


def fecha_desde_nombre(nombre: str) -> date | None:
    """20261212 en 'SELE-SAL-CONSTA.p20out2.20261212.tmp' o en 'registro-...-20260618.csv'."""
    m = _RE_FECHA_8.findall(nombre)
    if not m:
        return None
    s = m[-1]
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _abrir_gz(ruta: Path | None):
    return gzip.open(ruta, "wt", encoding="utf-8", newline="", compresslevel=6) if ruta else None


# ── ARCA: padrón de condición tributaria ─────────────────────────────────────

@dataclass
class StatsAfip:
    miembro: str = ""
    sin_denominacion: bool = True
    fecha_archivo: date | None = None
    lineas: int = 0
    pj: int = 0
    formato_malo: int = 0      # líneas de PJ con un largo distinto al esperado
    codigos_malos: int = 0     # ganancias/iva/empleador fuera de los códigos conocidos
    cuit_malos: int = 0

    def proporciones(self) -> dict:
        n = max(self.pj, 1)
        return {
            "formato_ok": 1 - self.formato_malo / n,
            "codigos_ok": 1 - self.codigos_malos / n,
            "cuit_ok": 1 - self.cuit_malos / n,
        }


def procesar_afip(ruta_zip: Path, tsv: Path, csv_job: Path | None = None,
                  gz: Path | None = None) -> StatsAfip:
    """
    Formatos (ver https://www.afip.gob.ar/genericos/cInscripcion/archivoCompleto.asp):
      sin denominación (out2), 21 caracteres:
        CUIT(11) GAN(2) IVA(2) MONO(2) INTEG(1) EMPL(1) ACT(2)
      con denominación (out1), 51 caracteres:
        CUIT(11) DENOM(30) GAN(2) IVA(2) MONO(2) INTEG(1) EMPL(1) ACT(2)
    """
    st = StatsAfip()
    with zipfile.ZipFile(ruta_zip) as z:
        st.miembro = next(n for n in z.namelist() if n.endswith(".tmp"))
        st.sin_denominacion = "out2" in st.miembro
        st.fecha_archivo = fecha_desde_nombre(st.miembro)
        largo_esperado = 21 if st.sin_denominacion else 51
        off = 0 if st.sin_denominacion else 30

        out_csv = open(csv_job, "w", encoding="utf-8", newline="") if csv_job else None
        w_csv = csv.writer(out_csv, lineterminator="\n") if out_csv else None
        out_gz = _abrir_gz(gz)
        try:
            if w_csv:
                w_csv.writerow(["cuit", "denominacion", "denominacion_norm", "ganancias", "iva", "empleador"])
            with z.open(st.miembro) as crudo, open(tsv, "w", encoding="utf-8", newline="") as out:
                for linea in io.TextIOWrapper(crudo, encoding="latin-1", errors="replace", newline=""):
                    st.lineas += 1
                    linea = linea.rstrip("\n\r")
                    if len(linea) < 11 or linea[:2] not in PREFIJOS_PJ:
                        continue
                    st.pj += 1
                    cuit = linea[:11]
                    # Mismas guardas de largo que preparar_padron.py.
                    g = linea[11 + off:13 + off].strip() if len(linea) > 12 + off else ""
                    i = linea[13 + off:15 + off].strip() if len(linea) > 14 + off else ""
                    e = linea[18 + off:19 + off].strip() if len(linea) > 18 + off else ""

                    if len(linea) != largo_esperado:
                        st.formato_malo += 1
                    if g not in GANANCIAS_OK or i not in IVA_OK or e not in EMPLEADOR_OK:
                        st.codigos_malos += 1
                    if not cuit_valido(cuit):
                        st.cuit_malos += 1
                        if not cuit.isdigit():
                            continue   # no entra a una columna bigint

                    fila = f"{cuit}\t{_tsv(g)}\t{_tsv(i)}\t{_tsv(e)}\n"
                    out.write(fila)
                    if out_gz:
                        out_gz.write(fila)
                    if w_csv:
                        denom = "" if st.sin_denominacion else linea[11:41].strip()
                        w_csv.writerow([
                            cuit, denom, normalizar_nombre(denom) if denom else "",
                            _GANANCIAS_TXT.get(g, g), _IVA_TXT.get(i, i),
                            "Sí" if e == "S" else "No",
                        ])
        finally:
            if out_csv:
                out_csv.close()
            if out_gz:
                out_gz.close()
    return st


# ── Registro Nacional de Sociedades ──────────────────────────────────────────

# Columnas que el job necesita sí o sí. Se buscan POR NOMBRE (el orden y
# algunos nombres cambiaron entre años: 2019 usa fecha_contrato_social).
_RN_REQUERIDAS = ("cuit", "razon_social", "dom_fiscal_provincia", "dom_legal_provincia", "actividad_codigo")
_RN_ALIAS = {
    "fecha_contrato": ("fecha_hora_contrato_social", "fecha_contrato_social"),
    "fecha_actualizacion": ("fecha_hora_actualizacion", "fecha_actualizacion"),
    "dom_fiscal_estado": ("dom_fiscal_estado_domicilio", "dom_fiscal_estado"),
}

# Valores que pandas.read_csv convierte en NaN por defecto. limpiar_padron.py
# (pandas) los escribía vacíos en el CSV; se imita para que el CSV del job
# diario no cambie. En la BASE se guardan tal cual.
_NA_PANDAS = {
    "", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND",
    "1.#QNAN", "<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null",
}


@dataclass
class StatsRn:
    miembro: str = ""
    fecha_archivo: date | None = None
    columnas: list = field(default_factory=list)
    faltan_columnas: list = field(default_factory=list)
    filas: int = 0
    filas_mal_formadas: int = 0   # distinta cantidad de campos que la cabecera
    cuits_pais: int = 0           # CUIT distintos (consecutivos) en todo el país
    filas_mza: int = 0
    cuits_mza: int = 0            # sociedades con domicilio en Mendoza
    cuits_fuera_seguidos: int = 0 # seguidas por nosotros, hoy fuera de Mendoza
    cuit_malos: int = 0
    estados_malos: int = 0        # actividad_estado fuera de AC/BD/vacío
    filas_csv_job: int = 0

    def proporciones(self) -> dict:
        n = max(self.filas, 1)
        return {
            "formato_ok": 1 - self.filas_mal_formadas / n,
            "codigos_ok": 1 - self.estados_malos / max(self.filas_mza, 1),
            "cuit_ok": 1 - self.cuit_malos / max(self.cuits_pais, 1),
        }


def _fecha_iso(v: str) -> str | None:
    m = _RE_FECHA_ISO.match(v or "")
    if not m:
        return None
    try:
        date.fromisoformat(m.group(1))
    except ValueError:
        return None
    return m.group(1)


def _fecha_hora(v: str) -> str | None:
    m = _RE_FECHA_HORA.match(v or "")
    if m:
        try:
            date.fromisoformat(m.group(1))
            return f"{m.group(1)} {m.group(2)}"
        except ValueError:
            return None
    return _fecha_iso(v)


def _float_pandas(v: str) -> str:
    """'810118' -> '810118.0', como lo escribía pandas (columna float por los vacíos)."""
    try:
        return repr(float(v))
    except ValueError:
        return v


def _entero(v: str) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def procesar_rn(ruta_zip: Path, cuits_seguidos: set[int], tsv_soc: Path, tsv_act: Path,
                csv_job: Path | None = None, gz: Path | None = None) -> StatsRn:
    """
    El CSV trae una fila por sociedad × actividad, de todo el país, ordenado
    por CUIT. Se queda con las sociedades con domicilio fiscal o legal en
    Mendoza, más las que ya seguimos aunque hoy estén en otra provincia (así
    una mudanza no se confunde con una desaparición).
    """
    st = StatsRn()
    with zipfile.ZipFile(ruta_zip) as z:
        st.miembro = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        st.fecha_archivo = fecha_desde_nombre(st.miembro)

        out_csv = open(csv_job, "w", encoding="utf-8", newline="") if csv_job else None
        w_csv = csv.writer(out_csv, lineterminator="\n") if out_csv else None
        out_gz = _abrir_gz(gz)
        w_gz = csv.writer(out_gz, lineterminator="\n") if out_gz else None
        try:
            with z.open(st.miembro) as crudo, \
                    open(tsv_soc, "w", encoding="utf-8", newline="") as o_soc, \
                    open(tsv_act, "w", encoding="utf-8", newline="") as o_act:
                lector = csv.reader(io.TextIOWrapper(crudo, encoding="utf-8-sig", errors="replace", newline=""))
                cab = next(lector)
                st.columnas = cab
                ix = {n: k for k, n in enumerate(cab)}
                st.faltan_columnas = [c for c in _RN_REQUERIDAS if c not in ix]
                if st.faltan_columnas:
                    return st
                for clave, nombres in _RN_ALIAS.items():
                    ix[clave] = next((ix[n] for n in nombres if n in ix), None)
                ncols = len(cab)

                def col(fila, nombre):
                    k = ix.get(nombre)
                    return fila[k] if k is not None and k < len(fila) else ""

                if w_csv:
                    w_csv.writerow(["cuit", "razon_social", "denominacion_norm", "fecha_hora_contrato_social",
                                    "actividad_codigo", "actividad_descripcion", "actividad_orden",
                                    "actividad_estado"])
                if w_gz:
                    w_gz.writerow(cab)

                cuit_ant = None
                for fila in lector:
                    st.filas += 1
                    if len(fila) != ncols:
                        st.filas_mal_formadas += 1
                    cuit = col(fila, "cuit").strip()
                    if cuit != cuit_ant:
                        st.cuits_pais += 1
                        if not cuit_valido(cuit):
                            st.cuit_malos += 1
                    nueva_sociedad = cuit != cuit_ant
                    cuit_ant = cuit
                    if not cuit.isdigit():
                        continue

                    fiscal = col(fila, "dom_fiscal_provincia")
                    legal = col(fila, "dom_legal_provincia")
                    en_mza = fiscal == "MENDOZA" or legal == "MENDOZA"
                    cuit_i = int(cuit)
                    if not en_mza and cuit_i not in cuits_seguidos:
                        continue

                    if w_gz:
                        w_gz.writerow(fila)
                    estado = col(fila, "actividad_estado")
                    if en_mza:
                        st.filas_mza += 1
                        if estado not in ESTADO_ACTIVIDAD_OK:
                            st.estados_malos += 1

                    if nueva_sociedad:
                        if en_mza:
                            st.cuits_mza += 1
                        else:
                            st.cuits_fuera_seguidos += 1
                        razon = col(fila, "razon_social")
                        o_soc.write("\t".join((
                            cuit, _tsv(razon), _tsv(normalizar_nombre(razon) if razon else None),
                            _tsv(col(fila, "tipo_societario") or None),
                            _tsv(_fecha_iso(col(fila, "fecha_contrato"))),
                            _tsv(fiscal or None), _tsv(col(fila, "dom_fiscal_localidad") or None),
                            _tsv(col(fila, "dom_fiscal_estado") or None),
                            _tsv(legal or None), _tsv(col(fila, "dom_legal_localidad") or None),
                            _tsv(_fecha_hora(col(fila, "fecha_actualizacion"))),
                            "t" if en_mza else "f",
                        )) + "\n")

                    codigo_txt = col(fila, "actividad_codigo").strip()
                    codigo = _entero(codigo_txt)
                    if codigo:   # vacío, no numérico o 0 = sin actividad
                        o_act.write("\t".join((
                            cuit, str(codigo), _tsv(_entero(col(fila, "actividad_orden"))),
                            _tsv(estado or None), _tsv(col(fila, "actividad_vigencia") or None),
                        )) + "\n")

                    # CSV del job diario: mismo filtro y formato que limpiar_padron.py.
                    if w_csv and en_mza and codigo_txt not in _NA_PANDAS and codigo != 0 and codigo is not None:
                        razon = col(fila, "razon_social")
                        razon_csv = "" if razon in _NA_PANDAS else razon
                        orden = col(fila, "actividad_orden")
                        w_csv.writerow([
                            cuit, razon_csv, normalizar_nombre(razon_csv if razon_csv else "nan"),
                            _na(col(fila, "fecha_contrato")),
                            _float_pandas(codigo_txt), _na(col(fila, "actividad_descripcion")),
                            "" if orden in _NA_PANDAS else _float_pandas(orden), _na(estado),
                        ])
                        st.filas_csv_job += 1
        finally:
            if out_csv:
                out_csv.close()
            if out_gz:
                out_gz.close()
    return st


def _na(v: str) -> str:
    return "" if v in _NA_PANDAS else v
