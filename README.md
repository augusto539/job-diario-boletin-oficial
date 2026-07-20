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

## Deploy

Cada push a `main` dispara `.github/workflows/build.yml` (build + push de
la imagen a `ghcr.io/augusto539/job-diario-boletin-oficial`). No hay job de
deploy por SSH: el timer de systemd en el servidor hace `docker pull` de
`:latest` antes de cada corrida diaria, así que una imagen nueva publicada
acá queda disponible sola para la próxima corrida programada.

Ver `deploy/README.md` para la instalación inicial y el detalle completo.
