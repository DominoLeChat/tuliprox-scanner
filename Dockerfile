FROM python:3.13-alpine

RUN apk add --no-cache ffmpeg tzdata ca-certificates \
 && pip install --no-cache-dir pyyaml==6.0.2

WORKDIR /app
COPY scanner/ /app/scanner/

ARG APP_COMMIT=""
ARG APP_DATE=""
ENV APP_COMMIT=$APP_COMMIT \
    APP_DATE=$APP_DATE

ENV PYTHONUNBUFFERED=1 \
    DONNEES=/data \
    PORT=8080 \
    TZ=Europe/Paris

VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/sante' % os.environ.get('PORT','8080'), timeout=5)" || exit 1

CMD ["python", "-m", "scanner"]
