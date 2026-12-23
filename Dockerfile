FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app
COPY appa.toml ./
ARG OPENAPPA_ENABLED=false
RUN if [ "$OPENAPPA_ENABLED" = true ]; then \
    python -c "import hashlib,io,tarfile,urllib.request,pathlib; data=urllib.request.urlopen('https://github.com/archestra-ai/OpenAPPA/releases/download/v0.50.0/appa-x86_64-unknown-linux-gnu.tar.gz').read(); assert hashlib.sha256(data).hexdigest()=='6597c6c77d1a3f45cdcfff1269d60253e912c232d8cfbd320a7efeb338501102'; t=tarfile.open(fileobj=io.BytesIO(data)); pathlib.Path('/usr/local/bin/appa').write_bytes(t.extractfile(next(m for m in t if m.name.split('/')[-1]=='appa' and m.isfile())).read())" && chmod 755 /usr/local/bin/appa && appa describe --config appa.toml --check; fi
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
ARG SERVICE_PACKAGE
COPY services/common ./services/common
COPY services/${SERVICE_PACKAGE} ./services/${SERVICE_PACKAGE}

RUN useradd --create-home --uid 10001 appuser && chown -R appuser:appuser /app
USER appuser

ARG APP_MODULE
ENV APP_MODULE=${APP_MODULE}
CMD ["sh", "-c", "uvicorn ${APP_MODULE}:app --host 0.0.0.0 --port ${PORT:-8000}"]

