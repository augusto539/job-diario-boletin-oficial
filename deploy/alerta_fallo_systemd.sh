#!/bin/sh
# Alerta de respaldo, disparada por job-diario-alerta-fallo.service (vía
# OnFailure= de job-diario.service) cuando el contenedor muere ANTES de que
# run_diario.py llegue a su propio except (ej. lo mata TimeoutStartSec, o
# crashea el intérprete) — run_diario.py:_enviar_alerta_fallo() no llega a
# correr en esos casos. Corre nativo en el host, independiente de la imagen:
# solo necesita curl.
set -eu

if [ -z "${RESEND_API_KEY:-}" ] || [ -z "${ALERTA_EMAIL_TO:-}" ]; then
    echo "alerta_fallo_systemd.sh: RESEND_API_KEY/ALERTA_EMAIL_TO no configurados, no se manda mail." >&2
    exit 0
fi

FROM="${ALERTA_EMAIL_FROM:-Job Diario <onboarding@resend.dev>}"

curl -fsS -X POST "https://api.resend.com/emails" \
    -H "Authorization: Bearer ${RESEND_API_KEY}" \
    -H "Content-Type: application/json" \
    -d @- <<JSON
{
  "from": "${FROM}",
  "to": ["${ALERTA_EMAIL_TO}"],
  "subject": "[Boletin Oficial] job-diario.service termino en fallo (systemd)",
  "text": "job-diario.service disparo OnFailure: el proceso probablemente murio antes de mandar su propia alerta (timeout o crash del interprete). Ver: journalctl -u job-diario.service --since -1h"
}
JSON
