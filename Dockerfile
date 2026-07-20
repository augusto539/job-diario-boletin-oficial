# Job diario del Boletín Oficial de Mendoza — no es un servicio HTTP, es un
# job batch (Type=oneshot en systemd, ver deploy/) que corre una vez al día:
# sin EXPOSE, sin healthcheck. python:3.13-slim (Debian, no alpine): psycopg2
# y pdfplumber tienen dependencias nativas que dan menos dolores de cabeza
# sobre glibc que sobre musl.

FROM python:3.13-slim
WORKDIR /app

# uid/gid 1001, no un "system user" arbitrario (useradd -r): en producción
# se monta un volumen del host sobre /app/data-runtime (ver
# deploy/job-diario.service) y Docker respeta el ownership del host para
# ese punto de montaje, ignorando el chown de esta imagen — si el uid de
# adentro no coincide con el dueño real del directorio del host, falla con
# PermissionError apenas intenta escribir ahí. 1001 es el uid real del
# usuario "ubuntu" del servidor (confirmado con "id ubuntu"); si se
# despliega en otro host, ajustar acá o el ownership de /opt/job-diario/data
# para que coincidan.
RUN groupadd -g 1001 app && useradd -u 1001 -g app app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Único directorio con permiso de escritura para el usuario no-root — todo
# el estado que tiene que persistir entre corridas (PDFs pendientes,
# ids_boletines.json, heartbeat.json, padrones ARCA regenerados) vive acá,
# montado como volumen en producción (ver deploy/job-diario.service). El
# resto de /app (código + data/Nomenclador CLAE.csv) queda de solo lectura.
RUN mkdir -p /app/data-runtime && chown -R app:app /app/data-runtime

USER app
ENTRYPOINT ["python", "run_diario.py"]
