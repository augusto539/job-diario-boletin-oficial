"""Configuración del job semanal: rutas, URLs y umbrales de los controles."""

import os
from datetime import date
from pathlib import Path


def _flag(nombre: str) -> bool:
    return os.environ.get(nombre, "").strip().lower() in ("1", "true", "si", "sí", "yes")


# Mismo volumen que el job diario (deploy/job-diario.service monta
# /opt/job-diario/data en /app/data-runtime).
DATA_DIR = Path(os.environ.get("BOLETIN_DATA_DIR", "/app/data-runtime"))
ARCA_DIR = DATA_DIR / "ARCA"
PADRONES_DIR = ARCA_DIR / "Padrones procesados"   # lo que lee el job diario
TRABAJO_DIR = ARCA_DIR / "Semanal"                # zips, TSV y CSV candidatos
HISTORICO_DIR = ARCA_DIR / "Historico"            # fotos filtradas .gz, una por semana

# Archivo SIN denominación (26,6 MB): validado el 16/12/2026 que trae
# exactamente los mismos CUIT y estados que el completo (85 MB) del mismo
# sábado. El nombre de ARCA no se usa (el job diario busca por nombre en el
# Registro Nacional), así que no hace falta bajar el grande.
URL_AFIP = os.environ.get(
    "ARCA_URL_AFIP",
    "https://www.afip.gob.ar/genericos/cInscripcion/archivos/SINapellidoNombreDenominacion.zip",
)
# API CKAN del portal de datos de Justicia (dataset Registro Nacional de Sociedades).
URL_CKAN_RN = os.environ.get(
    "ARCA_URL_CKAN_RN",
    "https://datos.jus.gob.ar/api/3/action/package_show?id=ee83de85-4305-4c53-9a9f-fd3d15e42c36",
)

# Apagado por defecto: si se enciende, el job diario empieza a enriquecer las
# sociedades nuevas con los padrones de la semana (hoy usa los de agosto).
ACTUALIZAR_CSV_JOB_DIARIO = _flag("ARCA_ACTUALIZAR_CSV_JOB_DIARIO")
# Saltea el control de "tope de cambios" (para una semana anómala legítima).
FORZAR = _flag("ARCA_FORZAR")

# Último paso: completar el CUIT de las sociedades cargadas sin él (completar.py).
# Prendido por defecto; ARCA_COMPLETAR_CUIT=0 lo apaga sin tocar los padrones.
COMPLETAR_CUIT = os.environ.get("ARCA_COMPLETAR_CUIT", "1").strip().lower() not in ("0", "false", "no")
CUIT_DESDE = date(2017, 1, 1)                     # primera publicación que se revisa: toda la base
CUIT_TOPE = int(os.environ.get("ARCA_CUIT_TOPE", "800"))   # más que esto en una semana es raro: no se aplica
CUIT_DIR = ARCA_DIR / "CUIT completados"          # la lista de cada corrida, para deshacerla

# Advisory lock: sigue la serie del job diario (727001 cargar_incremental,
# 727002 notificaciones, 727003 reproceso histórico).
LOCK_KEY = 727_004

# Controles de cordura (PLAN §2, paso 4). Si alguno falla, no se toca nada.
CONTROLES = {
    "afip": {
        "volumen_min": 0.90, "volumen_max": 1.10,   # filas válidas vs corrida OK anterior
        "codigos_ok_min": 0.999,
        "cuit_ok_min": 0.999,
        "formato_ok_min": 0.999,
        "tope_cambios": 0.03,                       # eventos / foto actual
    },
    "registro_nacional": {
        "volumen_min": 0.80, "volumen_max": 1.25,
        "codigos_ok_min": 0.999,
        "cuit_ok_min": 0.999,
        "formato_ok_min": 0.999,
        "tope_cambios": 0.15,
    },
}

# Límites de la sesión de Postgres del job: nunca pedir mucha RAM ni esperar
# (o hacer esperar) a la web.
SQL_WORK_MEM = os.environ.get("ARCA_SQL_WORK_MEM", "16MB")
SQL_LOCK_TIMEOUT = "5s"
SQL_STATEMENT_TIMEOUT = "15min"

HTTP_TIMEOUT = (30, 120)   # conexión, lectura (por bloque)
HTTP_REINTENTOS = 3
USER_AGENT = "job-semanal-padrones/1.0"
