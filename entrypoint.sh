#!/bin/sh
# Start as root only long enough to give /config to PUID:PGID, then run Tunerkit as that user.
# If the container was started with "user:" (not root), just run it.
set -e
cd /app
# "docker run tunerkit ffprobe …" etc.: run that command instead of the server
if [ $# -gt 0 ]; then exec "$@"; fi
CMD="python3 -m uvicorn tunerkit.main:app --host ${TK_LISTEN:-0.0.0.0} --port ${TK_PORT:-8795} --no-access-log --proxy-headers --forwarded-allow-ips=${TK_TRUSTED_PROXIES:-127.0.0.1}"
if [ "$(id -u)" = "0" ]; then
  PUID="${PUID:-1000}"; PGID="${PGID:-1000}"
  mkdir -p /config
  chown -R "$PUID:$PGID" /config
  exec su-exec "$PUID:$PGID" $CMD
fi
exec $CMD
