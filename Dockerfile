# Tunerkit: one small container. Python + ffmpeg (only used to remux HLS or streams a server can't play as-is).
# Pinned base, same as Library Doctor; moving to a new Alpine/ffmpeg is a deliberate change.
FROM python:3.12-alpine3.24@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89

RUN apk upgrade --no-cache && apk add --no-cache ffmpeg tzdata su-exec

# requirements.lock = exact versions the tests passed with (regenerate from requirements.txt deliberately)
COPY requirements.lock /tmp/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY app/ /app/
RUN chmod -R a+rX,go-w /app
COPY --chmod=755 entrypoint.sh /entrypoint.sh

ENV TK_DATA=/config \
    TK_LISTEN=0.0.0.0 \
    TK_PORT=8795 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PUID=1000 \
    PGID=1000

EXPOSE 8795
VOLUME ["/config"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD python3 -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('TK_PORT','8795'), timeout=5)" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
