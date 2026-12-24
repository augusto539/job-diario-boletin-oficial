"""
run_diario.py — orquestador del job diario.

Secuencia: descarga lo nuevo -> determina qué boletines faltan cargar (contra
Postgres, no contra un archivo local) -> extrae solo esos -> actualiza los
padrones ARCA (descarga + limpieza) -> enriquece -> carga incremental ->
limpieza de archivos que ya no hacen falta.

Todos los pasos corren contra las copias autocontenidas de
`dependencias_externas/` (DEP_DIR más abajo). Este repo nació como una
extracción de la carpeta `job diario/` del repo "Info Boletin Oficial" (el
que tiene el resto del pipeline: extracción, backfill manual, análisis
exploratorio) — estas copias eran vendorizadas y se comparaban contra los
originales de ese otro repo; desde el split, son el código de producción por
derecho propio, sin sincronización automática contra nada externo. Se siguen
modificando libremente para optimizar el caso de uso diario (ver p.ej. la
paralelización de llamadas a Claude dentro de un mismo PDF en
`extraer_sociedades.py`), y leen/escriben bajo `$BOLETIN_DATA_DIR`
(DATA_DIR más abajo — un volumen montado en producción, no una carpeta del
repo) vía variables de entorno (`BOLETIN_DOWNLOAD_DIR`,
`BOLETIN_ARCA_DESCARGAS_DIR`, `BOLETIN_ARCA_DIR`, etc.) en vez de rutas
relativas a su propia carpeta:

  - `Descargar boletines.py` y `extraer_sociedades.py` se invocan como
    subprocesos, con variables de entorno propias.
  - `post_procesar_excel.py` se IMPORTA (no se ejecuta su `main()`, así que
    su ruta de Excel fija nunca entra en juego) y se llaman directo sus
    funciones de enriquecimiento.
  - `actualizar_padrones.py` (y `preparar_padron.py`/`limpiar_padron.py`,
    que este importa) se invoca vía `actualizar_padrones_arca.py` (en la
    raíz de este repo), que agrega el paso de descarga que antes era manual.

Los archivos intermedios (extracción y enriquecimiento) son **CSV**, no Excel
— extraer_sociedades.py solo puede escribir Excel, así que ese paso genera un
.xlsx transitorio que se convierte a .csv y se borra al toque.

Al terminar una corrida exitosa se borran: los PDF de los boletines ya
cargados (de `$BOLETIN_DATA_DIR/PDFs/boletines/`) y toda la carpeta de
staging del día. Los padrones ARCA procesados (CLAEsMendoza.csv, Padrón
sociedades.csv) se conservan y reusan mientras tengan menos de
BOLETIN_PADRONES_MAX_HORAS (default 20h) -- descargar y reparsear con
pandas el Registro Nacional de Sociedades (~3M filas) en cada corrida fue
lo que de verdad tumbó el servidor durante el catch-up, no el tamaño de
los PDF.

Uso (pensado para correr contenedorizado, disparado por un timer de
systemd — ver deploy/):
    python run_diario.py

Variables de entorno necesarias: las mismas de siempre (ANTHROPIC_API_KEY,
DATABASE_URL o PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD) más
`BOLETIN_DATA_DIR` (default `/app/data-runtime`, pensado para un volumen
montado — ver Dockerfile/deploy/) y, opcionales, RESEND_API_KEY /
ALERTA_EMAIL_TO / ALERTA_EMAIL_FROM para la alerta de fallo.
"""

import json
import logging
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd

# DATA_DIR es un volumen montado en producción (ver deploy/job-diario.service),
# separado del código: JOB_DIR (la imagen) es de solo lectura salvo por acá.
DATA_DIR = Path(os.environ.get("BOLETIN_DATA_DIR", "/app/data-runtime"))
JOB_DIR = Path(__file__).resolve().parent
DEP_DIR = JOB_DIR / "dependencias_externas"
sys.path.insert(0, str(JOB_DIR))
sys.path.insert(0, str(DEP_DIR))

from transformaciones import conectar, es_vacio
import cargar_incremental
# Deshabilitado a propósito (ver bloque comentado en _enriquecer/main más
# abajo): la descarga+parseo de los padrones ARCA se va a mover a un job
# semanal aparte (sábados 3am), no a correr más desde acá. Mientras ese job
# no exista, el job diario reusa indefinidamente los padrones ya presentes
# en el volumen (Padrones procesados/) sin intentar refrescarlos nunca.
# import actualizar_padrones_arca

HEARTBEAT_FILE = DATA_DIR / "heartbeat.json"

# Fusible de costos: con 1 boletín/día como caso típico, un número mucho más
# alto de pendientes casi siempre significa que algo se desincronizó (p.ej.
# PDFs/boletines/ids_boletines.json no viajó al servidor o se corrompió) y
# Descargar boletines.py está redescubriendo ediciones desde la semilla
# original — sin este freno, la corrida intentaría extraer cientos de PDFs
# vía Claude en una sola pasada. Configurable por si alguna vez hace falta
# una corrida de catch-up legítima más grande.
MAX_PENDIENTES = int(os.environ.get("BOLETIN_MAX_PENDIENTES", "5"))

# Cuántos pendientes ATACAR de verdad en esta corrida (0 = sin límite, todos
# los que pasaron el fusible de arriba). Ver el comentario en main() donde
# se usa -- pensado para catch-ups grandes en un servidor chico.
BATCH_SIZE = int(os.environ.get("BOLETIN_BATCH_SIZE", "0"))


def _log_setup() -> None:
    # Loguea a stdout (no a archivo): corriendo en un contenedor, es
    # `docker logs`/journald (vía el wrapper de systemd) quien lo captura y
    # retiene — un volumen aparte solo para logs sería redundante.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler()],
    )


log = logging.getLogger("run_diario")


def _correr_descarga():
    log.info("Corriendo 'Descargar boletines.py' (modo diario, autodescubre lo nuevo)...")
    env = os.environ.copy()
    # La copia autocontenida vive en dependencias_externas/ — sin este
    # override descargaría a una carpeta PDFs/boletines/ nueva y vacía al
    # lado de la copia, en vez del PDFs/boletines/ real del repo.
    env["BOLETIN_DOWNLOAD_DIR"] = str(DATA_DIR / "PDFs" / "boletines")
    resultado = subprocess.run(
        [sys.executable, str(DEP_DIR / "Descargar boletines.py")],
        cwd=JOB_DIR, env=env, capture_output=True, text=True,
    )
    if resultado.stdout:
        log.info(resultado.stdout[-3000:])
    if resultado.returncode != 0:
        log.error(resultado.stderr[-3000:] if resultado.stderr else "(sin stderr)")
        raise RuntimeError(f"'Descargar boletines.py' salió con código {resultado.returncode}")


def _determinar_pendientes() -> dict:
    """{nombre_archivo: id_boletin} para los PDFs descargados que todavía no
    están en Postgres (boletines.id_pdf) — la fuente de verdad de qué ya se
    cargó, no un archivo de checkpoint local."""
    mapping_path = DATA_DIR / "PDFs" / "boletines" / "ids_boletines.json"
    mapping = json.loads(mapping_path.read_text(encoding="utf-8")) if mapping_path.exists() else {}

    conn = conectar()
    try:
        cur = conn.cursor()
        # Antes de decidir qué cargar (y de gastar en extracción): si a la
        # base le falta una columna que cargar_incremental escribe, abortar
        # acá con un mensaje claro en vez de a mitad de la carga.
        cargar_incremental.verificar_esquema(cur)
        cur.execute("SELECT id_pdf FROM boletines WHERE id_pdf IS NOT NULL")
        ya_cargados = {row[0] for row in cur.fetchall()}
    finally:
        conn.close()

    return {nombre: idb for nombre, idb in mapping.items() if str(idb) not in ya_cargados}


def _armar_carpeta_pendientes(pendientes: dict, staging_dir: Path) -> Path:
    """Arma la carpeta de symlinks desde cero en cada corrida — si quedaron
    symlinks de un intento anterior del mismo día (staging_dir es por
    fecha, así que una corrida fallida y reintentada el mismo día reutiliza
    la carpeta), extraer_sociedades.py los procesaría TODOS (no filtra por
    `pendientes`, solo lee lo que hay físicamente en la carpeta) — con
    BOLETIN_BATCH_SIZE de por medio, eso significa procesar de más sin que
    el recorte del batch tenga ningún efecto real. Bug real encontrado en
    producción: un batch recortado a 1 terminó igual mandando 7 PDFs a
    extraer_sociedades.py, porque la carpeta traía symlinks acumulados de
    tres intentos fallidos anteriores en el mismo día."""
    carpeta = staging_dir / "pendientes"
    if carpeta.exists():
        import shutil
        shutil.rmtree(carpeta)
    carpeta.mkdir(parents=True)
    boletines_dir = DATA_DIR / "PDFs" / "boletines"
    for nombre in pendientes:
        origen = boletines_dir / nombre
        destino = carpeta / nombre
        if origen.exists():
            destino.symlink_to(origen)
    return carpeta


def _correr_extraccion(carpeta_pendientes: Path, staging_dir: Path) -> Path | None:
    # extraer_sociedades.py solo sabe escribir Excel (no se modifica el
    # archivo) — se le da un nombre "_tmp" porque se convierte a CSV y se
    # borra apenas termina, para no dejar un intermedio pesado en disco.
    output_file_xlsx = staging_dir / "extraido_tmp.xlsx"
    checkpoint_file = staging_dir / "checkpoint.json"
    log.info(f"Corriendo 'extraer_sociedades.py' sobre {carpeta_pendientes} ...")
    env = os.environ.copy()
    env["BOLETIN_INPUT_DIR"] = str(carpeta_pendientes)
    env["BOLETIN_OUTPUT_FILE"] = str(output_file_xlsx)
    env["BOLETIN_CHECKPOINT"] = str(checkpoint_file)
    # Resumen de uso/costo de la API (ver _registrar_gasto_ia más abajo) --
    # alimenta la tarjeta "Gasto API" del panel de admin.
    env["BOLETIN_STATS_FILE"] = str(staging_dir / "stats_ia.json")
    # Sin esto, extraer_id_boletin() no encuentra ids_boletines.json (mira acá
    # abajo por qué import), "ID del boletín" sale vacío en cada fila, y
    # cargar_incremental.py termina insertando boletines.id_pdf=NULL en vez
    # del id real -- bug encontrado en producción, ver commit que lo corrige.
    env["BOLETIN_DOWNLOAD_DIR"] = str(DATA_DIR / "PDFs" / "boletines")
    resultado = subprocess.run(
        [sys.executable, str(DEP_DIR / "extraer_sociedades.py")],
        cwd=JOB_DIR, env=env, capture_output=True, text=True,
    )
    if resultado.stdout:
        log.info(resultado.stdout[-3000:])
    if resultado.returncode != 0:
        log.error(resultado.stderr[-3000:] if resultado.stderr else "(sin stderr)")
        raise RuntimeError(f"'extraer_sociedades.py' salió con código {resultado.returncode}")
    if not output_file_xlsx.exists():
        # Caso legítimo, no un error: el/los PDF(s) de hoy no tenían sección
        # "CONTRATOS SOCIALES" (ningún acto societario publicado ese día).
        log.info("No se extrajo ninguna sociedad hoy (sin sección Contratos Sociales).")
        return None

    output_csv = staging_dir / "extraido.csv"
    pd.read_excel(output_file_xlsx).to_csv(output_csv, index=False)
    output_file_xlsx.unlink()
    return output_csv


def _enriquecer(extraido_path: Path, staging_dir: Path) -> Path:
    import post_procesar_excel as pp  # import de solo-lectura; no se ejecuta pp.main()

    log.info(f"Enriqueciendo {extraido_path.name} (cruces ARCA), sin tocar el Excel maestro...")
    df = pd.read_csv(extraido_path)

    nombres_norm = df["Nombre de la sociedad"].apply(pp.normalizar_nombre)
    pp.insertar_o_actualizar(df, "Nombre normalizado", nombres_norm, despues_de="Nombre de la sociedad")

    lookup_registro = pp._cargar_registro_nacional()
    if lookup_registro is not None:
        df = pp._cruzar_registro_nacional(df, nombres_norm, lookup_registro)
        lookup_padron = pp._cargar_padron_cuits()
        if lookup_padron is not None:
            df = pp._cruzar_padron_cuits(df, df["CUIT empresa"], lookup_padron)
    else:
        log.warning("Se omiten los cruces con ARCA (no se encontró el padrón CLAEsMendoza.csv).")

    departamentos = df["Domicilio de la sociedad"].apply(pp.detectar_departamento)
    pp.insertar_o_actualizar(df, "Departamento", departamentos, despues_de="Domicilio de la sociedad")

    enriquecido_path = staging_dir / "enriquecido.csv"
    df.to_csv(enriquecido_path, index=False)
    log.info(f"Enriquecido guardado: {enriquecido_path}")
    return enriquecido_path


def _fecha_desde_nombre(nombre_archivo: str):
    m = re.search(r"(\d{8})", nombre_archivo)
    if not m:
        return None
    s = m.group(1)
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _registrar_gasto_ia(staging_dir: Path):
    """
    Persiste en Postgres el uso/costo estimado de la API que dejó
    extraer_sociedades.py en BOLETIN_STATS_FILE (ver ahí) -- alimenta la
    tarjeta "Gasto API" del panel de admin (reemplaza a la Usage & Cost
    Admin API de Anthropic, no disponible para cuentas individuales). Una
    fila por CORRIDA del job diario, no por boletín: extraer_sociedades.py
    procesa todos los PDFs de la corrida en un solo proceso y no desglosa
    el costo por boletín individual.
    """
    stats_file = staging_dir / "stats_ia.json"
    if not stats_file.exists():
        return
    datos = json.loads(stats_file.read_text(encoding="utf-8"))
    conn = conectar()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO gasto_extraccion_ia "
            "(llamadas, tokens_input, tokens_output, tokens_cache_write, tokens_cache_read, costo_usd) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (
                datos["llamadas"], datos["tokens_input"], datos["tokens_output"],
                datos["tokens_cache_write"], datos["tokens_cache_read"], datos["costo_usd"],
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _registrar_pendientes_sin_datos(pendientes: dict):
    """
    Para los boletines que no terminaron generando ninguna fila (0 sociedades
    extraídas), igual hay que dejar constancia en `boletines` — si no, el
    orquestador los reintentaría todos los días para siempre (la idempotencia
    depende exclusivamente de que id_pdf exista en esta tabla).
    """
    conn = conectar()
    try:
        cur = conn.cursor()
        registrados = 0
        for nombre, idb in pendientes.items():
            idp = str(idb)
            cur.execute("SELECT 1 FROM boletines WHERE id_pdf = %s", (idp,))
            if cur.fetchone():
                continue
            fecha = _fecha_desde_nombre(nombre)
            if fecha is None:
                log.warning(f"No se pudo determinar la fecha de '{nombre}' — se deja pendiente, no se registra.")
                continue
            cur.execute("INSERT INTO boletines (fecha, id_pdf) VALUES (%s, %s)", (fecha, idp))
            registrados += 1
            log.info(f"Boletín {idp} ({nombre}) registrado sin sociedades (sin Contratos Sociales).")
        conn.commit()
        return registrados
    finally:
        conn.close()


def _limpiar_archivos_procesados(pendientes: dict):
    """
    Borra de PDFs/boletines/ los PDFs de los boletines que quedaron
    confirmados en Postgres (cargados con datos o registrados vacíos) — ya
    no hacen falta, boletines.id_pdf es la fuente de verdad de qué se
    procesó. Se verifica contra Postgres (no se asume) antes de borrar nada.
    """
    if not pendientes:
        return
    conn = conectar()
    try:
        cur = conn.cursor()
        ids = [str(idb) for idb in pendientes.values()]
        cur.execute("SELECT id_pdf FROM boletines WHERE id_pdf = ANY(%s)", (ids,))
        confirmados = {row[0] for row in cur.fetchall()}
    finally:
        conn.close()

    boletines_dir = DATA_DIR / "PDFs" / "boletines"
    borrados = 0
    for nombre, idb in pendientes.items():
        if str(idb) in confirmados:
            pdf_path = boletines_dir / nombre
            if pdf_path.exists():
                pdf_path.unlink()
                borrados += 1
    if borrados:
        log.info(f"{borrados} PDF(s) de boletines ya cargados, borrados de PDFs/boletines/.")


PADRONES_MAX_HORAS = int(os.environ.get("BOLETIN_PADRONES_MAX_HORAS", "20"))


def _padrones_frescos(horas: int = PADRONES_MAX_HORAS) -> bool:
    """
    True si los padrones ya procesados existen y son recientes -- evita
    volver a descargar+parsear con pandas los ~3M de filas del Registro
    Nacional de Sociedades en cada corrida. Son registros nacionales que
    ARCA/AFIP no actualiza más que una vez al día, así que reusar el archivo
    de corridas anteriores del mismo día es seguro. Esto fue lo que de
    verdad tumbó el servidor durante el catch-up (no el PDF grande): con
    BOLETIN_BATCH_SIZE=1, cada lote repetía la descarga+parseo completo.
    """
    padrones_dir = DATA_DIR / "ARCA" / "Padrones procesados"
    import time
    limite = time.time() - horas * 3600
    for nombre in ("Padrón sociedades.csv", "CLAEsMendoza.csv"):
        p = padrones_dir / nombre
        if not p.exists() or p.stat().st_mtime < limite:
            return False
    return True


def _limpiar_staging(staging_dir: Path):
    import shutil
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
        log.info(f"Carpeta de staging del día borrada: {staging_dir}")


def _actualizar_heartbeat(ok: bool, detalle):
    HEARTBEAT_FILE.write_text(
        json.dumps(
            {"ultima_corrida": datetime.now().isoformat(), "ok": ok, "detalle": str(detalle)},
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )


def _calcular_resultado_corrida(pendientes: dict) -> dict | None:
    """
    Números para el mail de resultado (ver _enviar_resultado): sociedades y
    personas nuevas, y actualizaciones (sociedades ya existentes con un
    acto nuevo + personas ya existentes con un vínculo nuevo). Mismo truco
    que usa "Últimos datos cargados" en el panel de admin: procesar_boletin()
    (cargar_incremental.py) carga cada boletín en una sola transacción, y
    Postgres fija now()/created_at al inicio de la transacción -- así que
    todas las filas creadas al cargar un boletín comparten el mismo
    created_at exacto que el boletín, sin necesidad de heurísticas de fecha.
    """
    ids = [str(idb) for idb in pendientes.values()]
    if not ids:
        return None
    conn = conectar()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            WITH boletines_corrida AS (
                SELECT id, created_at FROM boletines WHERE id_pdf = ANY(%s)
            )
            SELECT
              (SELECT count(*) FROM sociedades s
                 JOIN boletines_corrida bc ON s.created_at = bc.created_at),
              (SELECT count(*) FROM personas_fisicas p
                 JOIN boletines_corrida bc ON p.created_at = bc.created_at),
              (SELECT count(DISTINCT s.id) FROM actos a
                 JOIN boletines_corrida bc ON bc.id = a.boletin_id
                 JOIN sociedades s ON s.id = a.sociedad_id
                 WHERE s.created_at <> bc.created_at),
              (SELECT count(DISTINCT v.persona_id) FROM vinculos v
                 JOIN actos a ON a.id = v.acto_alta_id
                 JOIN boletines_corrida bc ON bc.id = a.boletin_id
                 JOIN personas_fisicas p ON p.id = v.persona_id
                 WHERE p.created_at <> bc.created_at)
            """,
            (ids,),
        )
        soc_nuevas, per_nuevas, soc_actualizadas, per_actualizadas = cur.fetchone()

        cur.execute(
            """
            WITH boletines_corrida AS (
                SELECT id, created_at FROM boletines WHERE id_pdf = ANY(%s)
            )
            SELECT s.nombre_normalizado
            FROM sociedades s JOIN boletines_corrida bc ON s.created_at = bc.created_at
            ORDER BY s.nombre
            """,
            (ids,),
        )
        nombres_normalizados_nuevas = [r[0] for r in cur.fetchall()]

        # Las que esperaban publicación y se publicaron por un acto de hoy (ver
        # _upgrade_sociedad). Van en el mail para poder revisarlas: si el edicto
        # no trae CUIT se reconocen por nombre, y una vieja puede ser homónima.
        cur.execute(
            """
            SELECT s.id, s.nombre, s.fecha_constitucion
            FROM sociedades s
            WHERE s.visible AND s.publicada_en IN (SELECT created_at FROM boletines WHERE id_pdf = ANY(%s))
            ORDER BY s.nombre
            """,
            (ids,),
        )
        publicadas = cur.fetchall()

        return {
            "sociedades_nuevas": soc_nuevas,
            "personas_nuevas": per_nuevas,
            "actualizaciones": soc_actualizadas + per_actualizadas,
            "nombres_normalizados_nuevas": nombres_normalizados_nuevas,
            "publicadas": publicadas,
        }
    finally:
        conn.close()


def _detalle_sociedades_nuevas(enriquecido_path: Path, nombres_normalizados: list) -> str:
    """
    Arma el bloque de texto con el detalle de las sociedades nuevas para el
    mail de resultado, con los mismos campos que extraer_sociedades.py
    imprime por consola al terminar (ver el bloque "RESULTADO: N
    sociedad(es) extraida(s)" ahí) -- se leen del CSV enriquecido en vez de
    reconstruirlos desde la base porque "Nombres de los socios"/
    "Profesiones de los socios" no quedan como texto plano en ningún lado
    de Postgres (son relaciones vía vinculos/personas_fisicas).
    """
    if not nombres_normalizados or not enriquecido_path.exists():
        return ""
    df = pd.read_csv(enriquecido_path)
    if "Nombre normalizado" not in df.columns:
        return ""
    # keep="first": si una sociedad tuvo más de un acto el mismo día, alcanza
    # con mostrarla una vez.
    df_nuevas = df[df["Nombre normalizado"].isin(nombres_normalizados)].drop_duplicates(
        subset="Nombre normalizado", keep="first"
    )

    bloques = []
    for _, row in df_nuevas.iterrows():
        lineas = [
            f"{row['Nombre de la sociedad']}",
            f"    Tipo:    {row['Tipo de sociedad']}",
            f"    Fecha:   {row['Fecha del acto']}",
            f"    Capital: {row['Capital inicial']}",
            f"    Acto:    {row['Tipo de acto']}",
        ]
        if not es_vacio(row.get("Nombres de los socios")):
            lineas.append(f"    Nombres: {row['Nombres de los socios']}")
        if not es_vacio(row.get("Profesiones de los socios")):
            lineas.append(f"    Profs:   {row['Profesiones de los socios']}")
        if not es_vacio(row.get("Objeto social")):
            lineas.append(f"    Objeto:  {row['Objeto social']}")
        bloques.append("\n".join(lineas))

    return "\n\n".join(bloques)


def _enviar_resultado(resultado: dict, detalle_sociedades: str):
    api_key = os.environ.get("RESEND_API_KEY")
    to_addr = os.environ.get("ALERTA_EMAIL_TO")
    from_addr = os.environ.get("ALERTA_EMAIL_FROM", "Job Diario <no-responder@ingcome.com.ar>")
    if not api_key or not to_addr:
        log.warning("RESEND_API_KEY / ALERTA_EMAIL_TO no configurados — no se envía el mail de resultado.")
        return
    cuerpo = (
        f"Sociedades nuevas: {resultado['sociedades_nuevas']}\n"
        f"Personas físicas nuevas: {resultado['personas_nuevas']}\n"
        f"Actualizaciones (sociedades con acto nuevo + personas con vínculo nuevo): "
        f"{resultado['actualizaciones']}\n"
    )
    if resultado["publicadas"]:
        cuerpo += "\nEstaban sin publicar y se publicaron por un acto de hoy (revisar que sean la misma):\n"
        for sid, nombre, constitucion in resultado["publicadas"]:
            desde = f", constituida el {constitucion:%d/%m/%Y}" if constitucion else ""
            cuerpo += f"  {nombre}{desde} - https://ingcome.com.ar/sociedad/{sid}\n"
    if detalle_sociedades:
        cuerpo += f"\nSociedades nuevas:\n{'=' * 60}\n\n{detalle_sociedades}\n"
    try:
        import requests
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "from": from_addr,
                "to": [to_addr],
                "subject": "[Boletín Oficial] Resultado del job diario",
                "text": cuerpo,
            },
            timeout=15,
        )
        if resp.status_code >= 300:
            log.error(f"Resend devolvió {resp.status_code}: {resp.text}")
        else:
            log.info("Mail de resultado enviado.")
    except Exception:
        log.exception("No se pudo enviar el mail de resultado (Resend).")


def _notificar_backend(pendientes: dict):
    """
    Avisa al backend de la web que se cargaron boletines nuevos, para que
    cruce sus actos contra las suscripciones de notificación de los usuarios
    y mande los mails que correspondan (ver backend/src/notificaciones.ts en
    el repo "WEB Info Boletin Oficial").

    Se mandan solo los id_pdf, no la data extraída: ya está toda en Postgres
    y el backend igual necesita hacer JOIN contra sociedades/actos/vinculos
    para armar los links de los mails -- mandarla sería duplicar un contrato
    a mantener en sync entre los dos repos.

    En producción el contenedor de este job corre en la misma red de docker
    compose que la web (--network app_default, ver deploy/job-diario.service),
    así que le pega por el hostname interno del servicio y esto nunca sale a
    internet ni pasa por Caddy.

    Nunca levanta excepción: que la web esté caída no puede hacer fallar la
    corrida (los datos ya se cargaron bien) ni disparar la alerta de fallo. Si
    el POST se pierde, el cron de respaldo del backend lo cubre.
    """
    url = os.environ.get("BOLETIN_NOTIFICACIONES_URL")
    token = os.environ.get("JOB_WEBHOOK_TOKEN")
    if not url or not token:
        log.warning(
            "BOLETIN_NOTIFICACIONES_URL / JOB_WEBHOOK_TOKEN no configurados — "
            "no se avisa al backend (las notificaciones quedan para su cron de respaldo)."
        )
        return
    try:
        import requests
        resp = requests.post(
            url,
            headers={"X-Job-Token": token},
            json={"boletines": [str(idb) for idb in pendientes.values()]},
            timeout=15,
        )
        if resp.status_code >= 300:
            log.error(f"El backend devolvió {resp.status_code} al avisarle: {resp.text[:500]}")
        else:
            log.info(f"Backend notificado de {len(pendientes)} boletín(es) para cruzar.")
    except Exception:
        log.exception("No se pudo avisar al backend de los boletines nuevos.")


def _enviar_alerta_fallo(mensaje: str):
    api_key = os.environ.get("RESEND_API_KEY")
    to_addr = os.environ.get("ALERTA_EMAIL_TO")
    from_addr = os.environ.get("ALERTA_EMAIL_FROM", "Job Diario <no-responder@ingcome.com.ar>")
    if not api_key or not to_addr:
        log.warning("RESEND_API_KEY / ALERTA_EMAIL_TO no configurados — no se envía alerta por mail.")
        return
    try:
        import requests
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "from": from_addr,
                "to": [to_addr],
                "subject": "[Boletín Oficial] Falló el job diario",
                "text": mensaje,
            },
            timeout=15,
        )
        if resp.status_code >= 300:
            log.error(f"Resend devolvió {resp.status_code}: {resp.text}")
        else:
            log.info("Alerta de fallo enviada por mail.")
    except Exception:
        log.exception("No se pudo enviar la alerta por mail (Resend).")


def main():
    _log_setup()
    hoy = date.today().isoformat()
    staging_dir = DATA_DIR / "staging" / hoy
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        _correr_descarga()
        pendientes = _determinar_pendientes()
        if not pendientes:
            log.info("No hay boletines nuevos pendientes de cargar. Nada para hacer hoy.")
            _actualizar_heartbeat(ok=True, detalle="sin novedades")
            _limpiar_staging(staging_dir)
            return

        log.info(f"{len(pendientes)} boletín(es) pendiente(s): {sorted(pendientes.keys())}")
        if len(pendientes) > MAX_PENDIENTES:
            raise RuntimeError(
                f"{len(pendientes)} boletines pendientes supera el máximo esperado "
                f"({MAX_PENDIENTES}) — probable desincronización de "
                "ids_boletines.json en vez de una racha real de boletines nuevos. "
                "Se aborta ANTES de gastar en extracción (Claude). Revisar a mano; "
                "si es una corrida de catch-up legítima, subir BOLETIN_MAX_PENDIENTES."
            )

        # BOLETIN_BATCH_SIZE (opcional, default sin límite): recorta a los
        # primeros N pendientes de ESTA corrida, dejando el resto para la
        # próxima -- distinto de MAX_PENDIENTES (que solo decide si aborta
        # o no). Pensado para catch-ups grandes en un servidor chico: subir
        # MAX_PENDIENTES acepta que el backlog es legítimo, BATCH_SIZE
        # controla cuánto de ese backlog se ataca por corrida.
        if BATCH_SIZE and len(pendientes) > BATCH_SIZE:
            restantes = len(pendientes) - BATCH_SIZE
            pendientes = dict(sorted(pendientes.items())[:BATCH_SIZE])
            log.info(
                f"BOLETIN_BATCH_SIZE={BATCH_SIZE}: procesando {len(pendientes)} de esta corrida, "
                f"quedan {restantes} para corridas siguientes."
            )

        carpeta_pendientes = _armar_carpeta_pendientes(pendientes, staging_dir)
        extraido = _correr_extraccion(carpeta_pendientes, staging_dir)
        _registrar_gasto_ia(staging_dir)

        resumen = {"procesados": 0, "salteados": 0}
        if extraido is not None:
            # Deshabilitado a propósito: el job diario ya NO descarga ni
            # refresca los padrones ARCA -- reusa indefinidamente lo que ya
            # esté en Padrones procesados/ (ver import comentado arriba).
            # Refrescarlos va a ser trabajo de un job semanal aparte (sábados
            # 3am, todavía sin implementar). Si algún día se vuelve a activar
            # esto acá, _padrones_frescos()/PADRONES_MAX_HORAS siguen abajo.
            #
            # if _padrones_frescos():
            #     log.info(f"Padrones ARCA reusados (< {PADRONES_MAX_HORAS}h de antigüedad), sin re-descargar.")
            # else:
            #     log.info("Actualizando padrones ARCA (descarga + limpieza) antes de enriquecer...")
            #     actualizar_padrones_arca.actualizar()
            enriquecido = _enriquecer(extraido, staging_dir)
            resumen = cargar_incremental.cargar(enriquecido)
            log.info(f"Carga completa: {resumen}")

            if resumen.get("procesados", 0) > 0:
                resultado = _calcular_resultado_corrida(pendientes)
                if resultado is not None:
                    detalle = _detalle_sociedades_nuevas(
                        enriquecido, resultado["nombres_normalizados_nuevas"]
                    )
                    _enviar_resultado(resultado, detalle)
                _notificar_backend(pendientes)

        registrados_vacios = _registrar_pendientes_sin_datos(pendientes)
        if registrados_vacios:
            log.info(f"{registrados_vacios} boletín(es) registrados sin sociedades.")

        _actualizar_heartbeat(ok=True, detalle={**resumen, "sin_sociedades": registrados_vacios})

        # Limpieza post-éxito: libera espacio (PDFs ya cargados y toda la
        # carpeta de staging del día). Los padrones ARCA procesados NO se
        # borran acá -- se reusan mientras estén frescos (_padrones_frescos).
        _limpiar_archivos_procesados(pendientes)
        _limpiar_staging(staging_dir)
    except Exception as e:
        log.exception("El job diario falló.")
        _actualizar_heartbeat(ok=False, detalle=str(e))
        _enviar_alerta_fallo(f"Job diario falló: {e}\n\nVer log completo con: docker logs <container> (o journalctl -u job-diario.service).")
        sys.exit(1)


if __name__ == "__main__":
    main()
