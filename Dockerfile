FROM alpine:3.21

WORKDIR /app

COPY requirements.txt .

RUN apk add --no-cache python3 sqlite-libs ffmpeg tzdata && \
    if [ "$(uname -m)" = "x86_64" ]; then \
        apk add --no-cache libva intel-media-driver libva-intel-driver; \
    fi && \
    apk add --no-cache --virtual .build-deps py3-pip && \
    pip install --no-cache-dir --break-system-packages -r requirements.txt && \
    apk del .build-deps && \
    adduser -D -u 1000 appuser && \
    mkdir -p /config /tmp/hls && \
    chown -R appuser:appuser /app /config /tmp/hls

COPY --chown=appuser:appuser app.py .
COPY --chown=appuser:appuser iptv_proxy ./iptv_proxy

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1

USER appuser

EXPOSE 18888

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '18888') + '/health', timeout=3)" || exit 1

CMD ["python3", "app.py"]
