FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SWITCHYARD_HOST=0.0.0.0 SWITCHYARD_PORT=4000 SWITCHYARD_DATA_DIR=/data

WORKDIR /app
COPY pyproject.toml README.md ./
COPY switchyard ./switchyard
RUN pip install --no-cache-dir . && useradd -m -u 10001 yard && mkdir -p /data && chown yard /data
USER yard
VOLUME ["/data"]
EXPOSE 4000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:4000/health'); sys.exit(0)"
CMD ["switchyard", "serve"]
