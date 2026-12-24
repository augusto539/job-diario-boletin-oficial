"""Mail semanal con el resumen (uno solo por corrida, solo a ALERTA_EMAIL_TO)."""

from __future__ import annotations

import logging
import os

log = logging.getLogger("arca_semanal.resumen")

_NOMBRES = {"afip": "Padrón de ARCA", "registro_nacional": "Registro Nacional de Sociedades"}


def _lineas_cuit(cuit: dict) -> list[str]:
    lineas = ["== CUIT de sociedades cargadas sin él ==", f"Estado: {cuit['estado']}"]
    if cuit.get("motivo"):
        lineas.append(f"Motivo: {cuit['motivo']}")
    if "completadas" in cuit:
        lineas.append(f"Completadas: {cuit['completadas']}"
                      + (f" ({cuit['con_actividad']} con actividad)" if cuit["completadas"] else ""))
        lineas.append(f"Dudosas, para revisar a mano: {cuit['revisar']} | "
                      f"Todavía no están en el Registro: {cuit['no_estan']}")
    if cuit.get("informe"):
        lineas.append(f"Lista para deshacer: ARCA/CUIT completados/{cuit['informe']}")
    return lineas + [""]


def armar(informes: list[dict], extra: str | None = None, cuit: dict | None = None) -> tuple[str, str]:
    cuit = cuit or {"estado": "apagado"}
    estados = {i["estado"] for i in informes}
    if cuit["estado"] in ("error", "abortada"):
        estados.add(cuit["estado"])
    if estados & {"error", "abortada"}:
        asunto = "[Boletín Oficial] Job semanal ARCA: REVISAR (abortado o con error)"
    elif "ok" in estados:
        asunto = "[Boletín Oficial] Job semanal ARCA: padrones actualizados"
    elif cuit.get("completadas"):
        asunto = "[Boletín Oficial] Job semanal ARCA: CUIT completados"
    else:
        asunto = "[Boletín Oficial] Job semanal ARCA: sin cambios"

    lineas = []
    for i in informes:
        lineas.append(f"== {_NOMBRES.get(i['fuente'], i['fuente'])} ==")
        lineas.append(f"Estado: {i['estado']}" + (f" ({i['tipo']})" if i.get("tipo") else ""))
        if i.get("motivo"):
            lineas.append(f"Motivo: {i['motivo']}")
        if i.get("fecha_archivo"):
            lineas.append(f"Fecha del archivo: {i['fecha_archivo']}")
        if i.get("ventana"):
            lineas.append(f"Ventana: {i['ventana']}")
        if i.get("filas_validas") is not None:
            lineas.append(f"Sociedades en la foto: {i['filas_validas']:,}".replace(",", "."))
        if i["estado"] == "ok" and i.get("tipo") != "linea_base":
            lineas.append(
                f"Altas: {i.get('altas', 0)} | Ausencias: {i.get('ausencias', 0)} | "
                f"Reapariciones: {i.get('reapariciones', 0)} | Cambios de campo: {i.get('cambios', 0)}"
            )
            for campo, n in sorted((i.get("detalle") or {}).items(), key=lambda t: -t[1]):
                lineas.append(f"   {campo}: {n}")
            if i.get("en_nuestra_base") is not None:
                lineas.append(f"Eventos en sociedades de nuestra base: {i['en_nuestra_base']}")
        if i.get("duracion_seg") is not None:
            lineas.append(f"Duración: {i['duracion_seg']:.0f} s | RAM pico del proceso: {i.get('rss_pico_mb')} MB")
        if i.get("csv_job_diario"):
            lineas.append(f"CSV del job diario: {i['csv_job_diario']}")
        lineas.append("")
    if cuit["estado"] != "apagado":
        lineas += _lineas_cuit(cuit)
    if extra:
        lineas.append(extra)
        lineas.append("")
    lineas.append("Los padrones quedan en el esquema privado 'arca' de la base; a la web solo llegan "
                  "los CUIT completados, con su actividad y situación fiscal.")
    return asunto, "\n".join(lineas)


def enviar(asunto: str, cuerpo: str) -> None:
    api_key = os.environ.get("RESEND_API_KEY")
    to_addr = os.environ.get("ALERTA_EMAIL_TO")
    from_addr = os.environ.get("ALERTA_EMAIL_FROM", "Job Diario <no-responder@ingcome.com.ar>")
    if not api_key or not to_addr:
        log.warning("RESEND_API_KEY / ALERTA_EMAIL_TO no configurados: no se manda el resumen.")
        return
    try:
        import requests
        r = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"from": from_addr, "to": [to_addr], "subject": asunto, "text": cuerpo},
            timeout=15,
        )
        if r.status_code >= 300:
            log.error(f"Resend devolvió {r.status_code}: {r.text[:300]}")
        else:
            log.info("Resumen semanal enviado por mail.")
    except Exception:
        log.exception("No se pudo mandar el resumen por mail (Resend).")
