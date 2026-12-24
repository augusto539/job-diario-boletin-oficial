"""
Último paso del job semanal: les pone el CUIT a las sociedades que se cargaron
sin él, con las reglas de `completar_cuit.py` (nombre + fecha contra el Registro
Nacional; lo dudoso no se toca).

Corre aunque los padrones no hayan cambiado: durante la semana entran
sociedades nuevas. Si falla, los padrones ya quedaron guardados, no se escribe
ningún CUIT y el mail lo avisa.

Cada corrida que cambia algo deja su lista en ARCA/CUIT completados/, para
poder deshacerla.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from . import base, config

log = logging.getLogger("arca_semanal.completar")


def _ruta_informe() -> Path:
    config.CUIT_DIR.mkdir(parents=True, exist_ok=True)
    return config.CUIT_DIR / f"cuit_{datetime.now():%Y%m%d_%H%M%S}.csv"


def completar() -> dict:
    """Completa los CUIT en una transacción. Devuelve los datos para el mail."""
    if not config.COMPLETAR_CUIT:
        return {"estado": "apagado"}

    # Se importa acá porque arrastra pandas: así no ocupa memoria mientras se
    # procesan los padrones, ni un error suyo puede frenarlos.
    import completar_cuit as cc

    parcial = None
    conn = None
    try:
        conn = base.conectar()
        with conn.cursor() as cur:
            # El mismo lock que el job diario: no pueden cargar y completar a la vez.
            cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (cc.ci.LOCK_KEY,))
            if not cur.fetchone()[0]:
                raise RuntimeError("el job diario está cargando; se reintenta la semana que viene")
            resultados = cc.analizar(cur, config.CUIT_DESDE)
            aceptados = [r for r in resultados if r.estado == "aceptado"]
            cuenta = Counter(r.estado for r in resultados)
            inf = {"completadas": 0, "revisar": cuenta["revisar"], "no_estan": cuenta["no está"]}
            cc.resumir(resultados)
            if not aceptados:
                conn.rollback()
                return {**inf, "estado": "ok"}
            if len(aceptados) > config.CUIT_TOPE:
                conn.rollback()
                return {**inf, "estado": "abortada",
                        "motivo": f"se completarían {len(aceptados)} CUIT, más que el tope de {config.CUIT_TOPE}. "
                                  "Si es legítimo, correr completar_cuit.py a mano"}

            cambios = cc.preparar_cambios(cur, aceptados)
            final = _ruta_informe()
            parcial = final.with_name(final.name + ".part")
            cc.escribir_informe(str(parcial), aceptados)
            inf["completadas"] = cc.aplicar(cur, cambios)
            inf["con_actividad"] = sum(1 for c in cambios if c["actividades"])
        conn.commit()
        parcial.replace(final)
        return {**inf, "estado": "ok", "informe": final.name}
    except Exception as e:
        log.exception("No se pudieron completar los CUIT (los padrones no se afectan)")
        if conn is not None and not conn.closed:
            conn.rollback()
        if parcial is not None:
            parcial.unlink(missing_ok=True)
        return {"estado": "error", "motivo": f"{type(e).__name__}: {e}"}
    finally:
        if conn is not None:
            conn.close()
