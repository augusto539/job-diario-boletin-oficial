"""
Fuentes: ¿hay archivo nuevo? y descarga segura.

- ARCA: GET condicional con If-None-Match (ETag de la última corrida OK).
  Probado el 16/12/2026: el servidor responde 304 si no cambió, así que no
  hace falta bajar nada para enterarse.
- Registro Nacional: API CKAN (package_show); se compara la URL y el
  last_modified del recurso anual vigente con los de la última corrida OK.

La descarga va en bloques de 1 MB a un .part, con reintentos; se verifica el
tamaño contra Content-Length y el CRC del zip (testzip, memoria constante)
antes de renombrar. Nunca se descomprime a disco.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

from . import config

log = logging.getLogger("arca_semanal.fuentes")


@dataclass
class Descarga:
    cambio: bool                  # False = el servidor dijo "no cambió"
    url: str
    ruta: Path | None = None
    etag: str | None = None
    last_modified: datetime | None = None
    bytes: int | None = None
    sha256: str | None = None


def _sesion() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = config.USER_AGENT
    return s


def _last_modified(resp) -> datetime | None:
    v = resp.headers.get("Last-Modified")
    try:
        return parsedate_to_datetime(v) if v else None
    except (TypeError, ValueError):
        return None


def descargar(url: str, destino: Path, etag_anterior: str | None = None) -> Descarga:
    """GET (condicional si hay ETag) con reintentos. Devuelve cambio=False ante un 304."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    parcial = destino.with_suffix(destino.suffix + ".part")
    ultimo_error = None
    for intento in range(1, config.HTTP_REINTENTOS + 1):
        try:
            headers = {"If-None-Match": etag_anterior} if etag_anterior else {}
            with _sesion().get(url, headers=headers, stream=True, timeout=config.HTTP_TIMEOUT) as r:
                if r.status_code == 304:
                    return Descarga(cambio=False, url=url, etag=etag_anterior)
                r.raise_for_status()
                esperado = int(r.headers["Content-Length"]) if "Content-Length" in r.headers else None
                h = hashlib.sha256()
                n = 0
                with open(parcial, "wb") as f:
                    for bloque in r.iter_content(chunk_size=1024 * 1024):
                        f.write(bloque)
                        h.update(bloque)
                        n += len(bloque)
                if esperado is not None and n != esperado:
                    raise IOError(f"descarga incompleta: {n} de {esperado} bytes")
                verificar_zip(parcial)
                parcial.replace(destino)
                return Descarga(
                    cambio=True, url=url, ruta=destino, etag=r.headers.get("ETag"),
                    last_modified=_last_modified(r), bytes=n, sha256=h.hexdigest(),
                )
        except Exception as e:   # red, HTTP, zip corrupto: se reintenta igual
            ultimo_error = e
            log.warning(f"Descarga de {url} falló (intento {intento}/{config.HTTP_REINTENTOS}): {e}")
            parcial.unlink(missing_ok=True)
            if intento < config.HTTP_REINTENTOS:
                time.sleep(30 * intento)
    raise RuntimeError(f"No se pudo descargar {url}: {ultimo_error}")


def verificar_zip(ruta: Path) -> None:
    """Lee el zip entero y controla el CRC de cada miembro, con memoria constante."""
    with zipfile.ZipFile(ruta) as z:
        malo = z.testzip()
        if malo is not None:
            raise IOError(f"CRC inválido en {malo}")


def describir_archivo_local(ruta: Path) -> Descarga:
    """Para corridas con un zip local (--zip-afip / --zip-rn): sha256 y tamaño."""
    verificar_zip(ruta)
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloque)
    return Descarga(cambio=True, url=f"file://{ruta}", ruta=ruta, bytes=ruta.stat().st_size,
                    sha256=h.hexdigest())


_RE_RECURSO_ANUAL = re.compile(r"Registro Nacional de Sociedades\s*-\s*(\d{4})\s*$", re.I)


def recurso_rn_vigente() -> dict:
    """
    El recurso ANUAL más reciente del dataset (ej. "Registro Nacional de
    Sociedades - 2026"). Se excluyen las asociaciones sin fines de lucro, el
    muestreo y los "bimestres" (subconjuntos del anual).
    """
    r = _sesion().get(config.URL_CKAN_RN, timeout=config.HTTP_TIMEOUT)
    r.raise_for_status()
    recursos = r.json()["result"]["resources"]
    anuales = []
    for rec in recursos:
        m = _RE_RECURSO_ANUAL.search(rec.get("name") or "")
        if m and (rec.get("url") or "").lower().endswith(".zip"):
            anuales.append((int(m.group(1)), rec))
    if not anuales:
        raise RuntimeError("CKAN: no se encontró ningún recurso anual del Registro Nacional")
    anio, rec = max(anuales, key=lambda t: t[0])
    lm = rec.get("last_modified") or rec.get("metadata_modified") or ""
    return {
        "anio": anio,
        "nombre": rec.get("name"),
        "url": rec["url"],
        # CKAN da la hora en UTC sin zona.
        "last_modified": datetime.fromisoformat(lm).replace(tzinfo=timezone.utc) if lm else None,
        # Lo que se compara con la corrida anterior (se guarda en corridas.etag).
        "version": f"ckan:{lm}",
    }
