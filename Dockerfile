# Imagen única para el panel web y el programador. La base de Playwright trae
# Chromium y sus dependencias del sistema, que el scraping de ARCA necesita.
# Su versión tiene que coincidir con la de playwright en requirements.txt.
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Argentina/Buenos_Aires

WORKDIR /app

COPY requirements.txt requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-web.txt

COPY main.py ./
COPY src ./src
COPY scripts ./scripts

# Datos (base SQLite, descargas) y certificados viven en volúmenes, no en la imagen.
VOLUME ["/app/data", "/app/.certs"]

CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "src.web.app:main()"]
