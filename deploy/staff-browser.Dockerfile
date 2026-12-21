# Build this dependency image on a trusted online builder, never from a production checkout.
FROM python:3.12-slim-bookworm
COPY requirements.txt /tmp/requirements.txt
RUN --mount=type=secret,id=public_ca \
    if [ -f /run/secrets/public_ca ]; then export PIP_CERT=/run/secrets/public_ca; fi; \
    apt-get update && apt-get install -y --no-install-recommends chromium fonts-noto-cjk fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --only-binary=:all: -r /tmp/requirements.txt playwright==1.55.0 \
    && pip check && python -c "import playwright.sync_api, flask, boto3, PIL" && chromium --version
