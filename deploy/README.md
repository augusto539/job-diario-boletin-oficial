# Instalación del job diario en Oracle Cloud (contenedorizado)

## Prerrequisitos

- El servidor ya corre el `docker-compose.prod.yml` del repo "WEB Info
  Boletin Oficial" (Postgres + app + Caddy), con schema y datos migrados.
- Docker instalado en el host (ya lo está, lo usa la app web).
- **NO hace falta hacer `docker login ghcr.io`**, y conviene NO hacerlo: el
  paquete `job-diario-boletin-oficial` es público, así que el pull anónimo
  funciona. Peor todavía, una credencial guardada de `ghcr.io` que después
  vence hace fallar el pull con `denied` aunque el paquete sea público
  (Docker prioriza la credencial por sobre el acceso anónimo). Eso rompió el
  job tres veces en 2026 — la credencial era un token efímero de Actions
  (`ghs_...`) ya expirado. Por eso `job-diario.service` pullea con
  `--config /opt/job-diario/docker-anon`, un directorio de config vacío que
  se crea en el paso 1 de la instalación: así el pull ignora
  `~/.docker/config.json` por completo y da igual si alguna vez aparece una
  credencial ahí.

**No hace falta clonar este repo al servidor** — todo el código vive
horneado en la imagen (`ghcr.io/augusto539/job-diario-boletin-oficial`),
publicada automáticamente por `.github/workflows/build.yml` en cada push a
`main`. Lo único que hay que copiar a mano son los 3 archivos de esta
carpeta que arman el trigger (systemd) y la config.

## Instalación

```bash
# 1. Carpetas del servidor. "docker-anon" queda VACÍA a propósito: es el
#    --config del pull de job-diario.service, para que ignore cualquier
#    credencial de ghcr.io guardada (ver Prerrequisitos).
sudo mkdir -p /opt/job-diario/data/PDFs/boletines
sudo mkdir -p /opt/job-diario/docker-anon
sudo chown -R $(whoami) /opt/job-diario

# 2. Confirmar el nombre real de la red de docker compose de la app web
#    (job-diario.service asume "app_default" — se deriva del nombre del
#    directorio "~/app" donde corre ese compose; si no coincide, ajustar
#    --network en job-diario.service ANTES de instalarlo).
docker network ls

# 3. Copiar a mano (scp desde tu máquina, o pegar el contenido):
#    - deploy/.env.example de este repo -> /opt/job-diario/.env
#      (completar ANTHROPIC_API_KEY, DATABASE_URL, RESEND_API_KEY, etc.)
#    - deploy/alerta_fallo_systemd.sh -> /opt/job-diario/alerta_fallo_systemd.sh
scp "deploy/.env.example" usuario@servidor:/opt/job-diario/.env
scp "deploy/alerta_fallo_systemd.sh" usuario@servidor:/opt/job-diario/alerta_fallo_systemd.sh
# en el servidor, después: nano /opt/job-diario/.env  (completar los valores reales)

# 4. Sembrar ids_boletines.json (mapeo nombre-de-archivo -> ID de edición).
#    Chico, no son los ~2300 PDFs históricos — como ya están todos cargados
#    en Postgres, el orquestador nunca los va a volver a pedir. Sin este
#    archivo, la descarga empezaría a redescubrir ediciones desde la semilla
#    original en vez de seguir desde la última conocida.
scp "PDFs/boletines/ids_boletines.json" usuario@servidor:/opt/job-diario/data/PDFs/boletines/

# 5. Traer la imagen una vez a mano para validar red/registry antes de
#    instalar el timer. Con --config (igual que el service) para no depender
#    de credenciales; sin login, el paquete es público.
docker --config /opt/job-diario/docker-anon pull ghcr.io/augusto539/job-diario-boletin-oficial:latest

# 6. Instalar las 3 units de systemd
sudo cp deploy/job-diario.service /etc/systemd/system/
sudo cp deploy/job-diario-alerta-fallo.service /etc/systemd/system/
sudo cp deploy/job-diario.timer /etc/systemd/system/
sudo systemctl daemon-reload

# 7. Probar UNA corrida manual antes de confiar en el timer
sudo systemctl start job-diario.service
journalctl -u job-diario.service -f   # seguir el log en vivo (stdout del contenedor)

# 8. Si la corrida manual salió bien, activar el timer
sudo systemctl enable --now job-diario.timer
systemctl list-timers job-diario.timer   # confirmar la próxima ejecución programada
```

## Verificar que sigue corriendo (uso normal)

```bash
# Última corrida (heartbeat, actualizado por run_diario.py en cada ejecución)
cat /opt/job-diario/data/heartbeat.json

# Logs de las últimas corridas (stdout del contenedor, vía journald)
journalctl -u job-diario.service --since "7 days ago"

# Próximo disparo programado
systemctl list-timers job-diario.timer
```

Si falla, además de quedar en `heartbeat.json` con `"ok": false`, llega un
mail vía Resend a `ALERTA_EMAIL_TO` — configurar esa dirección como **VIP en
la app Mail de iOS** (Contactos → marcar como VIP, o desde el propio mail
recibido → "Agregar a VIP") para que suene sola aunque el resto de las
notificaciones esté silenciado. Esa alerta la manda `run_diario.py` cuando
atrapa una excepción; si en cambio el contenedor muere antes de llegar ahí
(lo mata `TimeoutStartSec`, o crashea el intérprete),
`job-diario-alerta-fallo.service` (disparado por `OnFailure=`) manda un
segundo mail de respaldo, corriendo nativo en el host (no depende de que el
contenedor haya llegado a arrancar).

## Actualizar el código

Un `git push` a `main` de este repo dispara `.github/workflows/build.yml`
(build + push a ghcr.io) — no hace falta ninguna acción en el servidor: la
próxima vez que dispare `job-diario.timer`, `ExecStartPre` en
`job-diario.service` hace `docker pull` de `:latest` antes de correr, así
que la imagen nueva se usa sola. Para forzar una actualización inmediata sin
esperar al timer:

```bash
docker pull ghcr.io/augusto539/job-diario-boletin-oficial:latest
sudo systemctl start job-diario.service
```

## Notas

- El horario del `.timer` (09:30 UTC = 06:30 hora Mendoza) asume que la
  instancia tiene el reloj en UTC — confirmar con `timedatectl` y ajustar
  `OnCalendar` si no es así.
- `--network app_default` en `job-diario.service` asume que el
  `docker-compose.prod.yml` de la app web corre desde un directorio llamado
  `app` en el servidor (el nombre de proyecto de compose, del que Docker
  deriva el nombre de la red default, es el basename del directorio) — si
  se movió a otro lado, ajustar ese flag antes de instalar (paso 2 de
  arriba).
- Nada de este despliegue se hizo automáticamente: estos archivos son para
  que vos los instales en tu instancia real, siguiendo los pasos de arriba.
