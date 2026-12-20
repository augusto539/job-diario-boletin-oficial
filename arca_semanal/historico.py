"""
Copia del histórico (ARCA/Historico/*.gz) a un bucket de Object Storage aparte.

Por qué: esas fotos filtradas solo viven en el disco de la VM y no se pueden
volver a bajar (ARCA publica solo el archivo vigente). El bucket de los
backups de la base borra todo a los 60 días, así que acá se usa OTRO bucket,
sin regla de borrado.

Cómo: PUT a una URL pre-autenticada (PAR) de solo escritura, en la variable
ARCA_HISTORICO_PAR_URL (termina en .../o/). Es el mismo mecanismo que usa
backup-postgres.sh con OFFSITE_PAR_URL. La URL es un secreto: nunca se loguea.

Es idempotente y se recupera solo: junto a cada archivo subido queda un
marcador `.subido`; en cada corrida se suben los que no lo tienen (así se
sube también lo que ya existía y lo que falló la semana anterior). Un PUT del
mismo nombre pisa el objeto, así que repetir es inocuo.

NUNCA hace fallar la corrida: la base ya quedó bien; si la subida falla, se
avisa en el mail del resumen y se reintenta la semana siguiente.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import requests

from . import config

log = logging.getLogger("arca_semanal.historico")

REINTENTOS = 3


def _marcador(f: Path) -> Path:
    return f.with_name(f.name + ".subido")


def pendientes() -> list[Path]:
    if not config.HISTORICO_DIR.exists():
        return []
    return sorted(f for f in config.HISTORICO_DIR.glob("*.gz") if not _marcador(f).exists())


def _subir(url_base: str, f: Path) -> None:
    destino = url_base.rstrip("/") + "/" + f.name
    ultimo = None
    for intento in range(1, REINTENTOS + 1):
        try:
            with open(f, "rb") as datos:   # streaming: no se carga el archivo en memoria
                r = requests.put(destino, data=datos, timeout=config.HTTP_TIMEOUT,
                                 headers={"User-Agent": config.USER_AGENT})
            if r.status_code < 300:
                return
            ultimo = f"HTTP {r.status_code}: {r.text[:160]}"
        except requests.RequestException as e:
            # str(e) puede traer la URL entera (con el token del PAR): se muestra solo el tipo.
            ultimo = type(e).__name__
        log.warning(f"Subida de {f.name} falló (intento {intento}/{REINTENTOS}): {ultimo}")
    raise RuntimeError(ultimo)


def sincronizar() -> str | None:
    """Devuelve una línea para el mail, o None si no hay nada que informar."""
    url = os.environ.get("ARCA_HISTORICO_PAR_URL", "").strip()
    falta = pendientes()
    if not url:
        return ("Histórico fuera del servidor: ARCA_HISTORICO_PAR_URL no configurada "
                f"({len(falta)} archivo(s) solo en el disco de la VM)") if falta else None
    if not falta:
        return None
    subidos, fallidos = [], []
    for f in falta:
        try:
            _subir(url, f)
            _marcador(f).touch()
            subidos.append(f.name)
        except Exception as e:
            fallidos.append(f"{f.name} ({e})")
    log.info(f"Histórico subido al bucket: {len(subidos)} archivo(s)")
    linea = f"Histórico en el bucket: {len(subidos)} archivo(s) subido(s)"
    if subidos:
        linea += ": " + ", ".join(subidos)
    if fallidos:
        linea += f". FALLARON {len(fallidos)} (se reintentan la semana próxima): " + "; ".join(fallidos)
    return linea
