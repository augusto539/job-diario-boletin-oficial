#!/bin/sh
# Alerta de respaldo, disparada por job-diario-alerta-fallo.service (vía
# OnFailure= de job-diario.service) cuando el contenedor muere ANTES de que
# run_diario.py llegue a su propio except (ej. lo mata TimeoutStartSec, o
# crashea el intérprete) — run_diario.py:_enviar_alerta_fallo() no llega a
# correr en esos casos. Corre nativo en el host, independiente de la imagen:
# solo necesita curl.
set -eu

# Unidad que falló: la pasa como argumento la unit de alerta
# (job-semanal-arca-alerta-fallo.service pasa "job-semanal-arca.service").
# Sin argumento, job-diario.service, como siempre.
UNIDAD="${1:-job-diario.service}"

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
  "subject": "[Boletin Oficial] ${UNIDAD} termino en fallo (systemd)",
  "text": "${UNIDAD} disparo OnFailure: el proceso probablemente murio antes de mandar su propia alerta (timeout, OOM o crash del interprete). Ver: journalctl -u ${UNIDAD} --since -1h"
}
JSON
