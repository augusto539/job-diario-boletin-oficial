# Job diario del Boletín Oficial de Mendoza — no es un servicio HTTP, es un
# job batch (Type=oneshot en systemd, ver deploy/) que corre una vez al día:
# sin EXPOSE, sin healthcheck. python:3.13-slim (Debian, no alpine): psycopg2
# y pdfplumber tienen dependencias nativas que dan menos dolores de cabeza
# sobre glibc que sobre musl.

FROM python:3.13-slim
WORKDIR /app

RUN groupadd -r app && useradd -r -g app app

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
