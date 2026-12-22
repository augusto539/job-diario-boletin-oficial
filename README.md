# Job diario — Boletín Oficial de Mendoza

Job batch (corre una vez al día, disparado por un timer de systemd) que
descarga la edición nueva del Boletín Oficial de Mendoza, extrae las
sociedades constituidas (vía Claude), las enriquece con datos de ARCA/AFIP,
y las carga incrementalmente a la misma base Postgres (`boletin_sociedades`)
que usa la app web.

## Relación con los otros dos repos

Este proyecto nació como una extracción de la carpeta `job diario/` del
repo **"Info Boletin Oficial"**. Los tres repos tienen ciclos de vida y
propósitos distintos:

| Repo | Qué es |
|---|---|
| [`WEB Info Boletin Oficial`](https://github.com/augusto539/Web-Boletin-Oficial) | La app web (React + PostGraphile), consume la misma base. |
| [`Extraccion-de-Informacion-del-Boletin-Oficial-Mendoza`](https://github.com/augusto539/Extraccion-de-Informacion-del-Boletin-Oficial-Mendoza) | Backfill histórico manual, análisis exploratorio de datos, padrones ARCA. |
| **Este repo** | El único que corre en producción de forma automática y recurrente — carga incremental día a día. |

Las tres bases de datos son la misma instancia de Postgres en el servidor
de Oracle Cloud; cada repo tiene su propio deploy independiente (ver
`deploy/README.md`).

## Estructura

```
Dockerfile                     imagen del job (python:3.13-slim)
run_diario.py                  orquestador (secuencia completa del día)
cargar_incremental.py          carga a Postgres (INSERT/UPDATE incremental)
transformaciones.py            parsing de filas del Excel/CSV -> filas de Postgres
actualizar_padrones_arca.py    descarga + limpieza de los padrones ARCA/AFIP
dependencias_externas/         copias autocontenidas de los scripts de extracción
                                (descarga de PDFs, extracción vía Claude,
                                enriquecimiento) — código de producción por
                                derecho propio, no sincronizado contra nada externo
data/Nomenclador CLAE.csv      referencia estática, horneada en la imagen
deploy/                        units de systemd + instrucciones de instalación
tests/                         tests (unittest, sin dependencias extra)
```

## Cómo correr

Pensado para correr contenedorizado — ver `deploy/README.md` para la
instalación completa en producción (Docker + systemd timer, sin necesidad
de clonar este repo al servidor: la imagen ya viene con todo).

Localmente, para probar:

```bash
docker build -t job-diario-boletin-oficial .
docker run --rm \
  --env-file deploy/.env \
  -v "$(pwd)/data-runtime:/app/data-runtime" \
  job-diario-boletin-oficial
```

Variables de entorno necesarias: `ANTHROPIC_API_KEY`, `DATABASE_URL` (o
`PGHOST`/`PGPORT`/`PGDATABASE`/`PGUSER`/`PGPASSWORD`), `BOLETIN_DATA_DIR`
(default `/app/data-runtime`, ver Dockerfile) y, opcionales,
`RESEND_API_KEY`/`ALERTA_EMAIL_TO`/`ALERTA_EMAIL_FROM` para la alerta de
fallo por mail. Ver `deploy/.env.example`.

### Tests

```bash
python -m unittest discover tests -v
```

`tests/test_extraer_bloques.py` cubre la detección de la sección CONTRATOS
SOCIALES (dónde empieza y dónde termina). Los casos con PDFs reales son
opcionales: se activan con `BOLETIN_PDFS_PRUEBA=/carpeta/con/pdfs` (ver el
docstring del test para qué boletines bajar). `tests/test_reproceso_complementar.py`
cubre qué filas de una re-extracción ya están cargadas (sin base de datos).

### Reprocesar boletines a los que les faltaron edictos

Para boletines que ya están cargados pero incompletos (p. ej. el corte de la
sección en «DISPOSICIONES TRANSITORIAS», corregido en dic-2026). No borra
nada: agrega solo los actos que faltan. Se corre en el servidor, dentro de la
imagen del job (necesita la API de Claude, los padrones ARCA y la base):

```bash
RUN='flock -w 600 /run/lock/boletin-jobs.lock docker run --rm --network app_default --memory=800m --memory-swap=1600m --cpus=0.5 --env-file /opt/job-diario/.env -v /opt/job-diario/data:/app/data-runtime --entrypoint python ghcr.io/augusto539/job-diario-boletin-oficial:latest'

# 1. Gratis: baja los PDFs y cuenta edictos por boletín contra los actos cargados.
$RUN preparar_reproceso.py 32513 32540 32572 --sin-extraer --salida /app/data-runtime/reproceso/dic26

# 2. Gasta API (~1 llamada cada 2 edictos): extrae y enriquece -> enriquecido.csv.
$RUN preparar_reproceso.py 32513 32540 32572 --salida /app/data-runtime/reproceso/dic26

# 3. Simula: ejecuta las inserciones reales dentro de una transacción y las
#    deshace; los conteos son exactos y no queda nada escrito.
$RUN reproceso_historico.py /app/data-runtime/reproceso/dic26/enriquecido.csv --complementar --dry-run

# 4. Igual que el 3, sin --dry-run: confirma los cambios.
$RUN reproceso_historico.py /app/data-runtime/reproceso/dic26/enriquecido.csv --complementar
```

- Es idempotente: repetir el paso 4 no agrega nada. Si en el paso 2 la API
  falla (límite de tasa, conexión, 5xx, clave), el extractor termina con error
  sin generar archivo (los 5xx y el rate limit se reintentan antes); repetir el
  paso 2 con la misma `--salida`. Si solo hubo respuestas sin JSON válido
  tras los reintentos, el script termina con código 2 y el archivo es parcial:
  repetir 2, 3 y 4 completa lo que falte.
- Un boletín se saltea, con aviso, si algún acto ya cargado no matchea con
  ninguna fila de la re-extracción: agregar ahí podría duplicar sociedades.
- Este script no dispara avisos a suscriptores. Los actos nuevos solo avisan si
  el boletín se cargó hace menos de 7 días (ventana del cron de respaldo del
  worker de notificaciones) o si alguien dispara las notificaciones de ese
  boletín a mano desde el panel de admin. Como no se borra ningún acto, los
  avisos ya enviados de los actos viejos no se repiten.
- Correrlo fuera del horario del job diario (09:30 UTC los días hábiles).

## Deploy

Cada push a `main` dispara `.github/workflows/build.yml` (build + push de
la imagen a `ghcr.io/augusto539/job-diario-boletin-oficial`). No hay job de
deploy por SSH: el timer de systemd en el servidor hace `docker pull` de
`:latest` antes de cada corrida diaria, así que una imagen nueva publicada
acá queda disponible sola para la próxima corrida programada.

Ver `deploy/README.md` para la instalación inicial y el detalle completo.
